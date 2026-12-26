"""A short-lived iroh endpoint for a single, explicitly opened project invitation."""

import asyncio
import hmac
import re
import time
from contextlib import asynccontextmanager

import iroh

from . import governance, maintenance, project_join as join, synchronization as sync
from .agents import DESKTOP_CLIENTS
from .files import check
from .link import address
from .membership import encode

ALPN = b"agent-teamwork/project-join/1"
PREFIX = "teamwork://project/"
INVALID = "Проверьте ссылку и срок приглашения"
OFFLINE = "Не удалось связаться с главой. Проверьте, открыто ли приглашение"
REJECTED = b'{"state":"rejected"}'
DECLINED = b'{"state":"declined"}'
WAIT = b'{"state":"waiting"}'


def network(*, guest, internet, listen=None, remote=None):
    """Validate the chosen transport before allocating an endpoint or requesting a link."""
    if internet is True:
        check(listen is None and remote is None, "Выберите один режим подключения")
        return {"internet": True}
    check(internet is False and isinstance(listen, str) and bool(listen)
          and (isinstance(remote, str) and bool(remote) if guest else remote is None),
          "Для прямого подключения укажите IP и порт каждой стороны.")
    try:
        options = dict(internet=False, listen=address(listen))
        if guest:
            options["remote"] = address(remote)
            check(options["remote"] != options["listen"], INVALID)
        return options
    except (ValueError, TypeError):
        raise ValueError("Укажите разные адреса в формате IP:порт. Порт от 1024 до 65535.") from None


def parse(value, *, expected_id=None):
    check(isinstance(value, str) and len(value) <= 256, INVALID)
    match = re.fullmatch(re.escape(PREFIX) + r"([a-f0-9]{64})/([a-f0-9]{64})/([a-f0-9]{48})", value.strip())
    check(match, INVALID)
    if expected_id is not None:
        check(isinstance(expected_id, str) and expected_id.strip().lower() == match[1],
              "ID проекта не совпадает. Сверьте его с главой.")
    return match.groups()


async def preflight(p):
    check(p.provider not in DESKTOP_CLIENTS, "Для профилей чата доступно только локальное подключение")
    maintenance.ready()
    await p.verify()
    check(not p.paused(), join.INVALID)


@asynccontextmanager
async def endpoint(key, *, internet=False, listen=None):
    check(type(internet) is bool and bool(listen) != internet, "Выберите один режим подключения")
    opts = {"secret_key": key.to_bytes(), "alpns": [ALPN]}
    if internet:
        opts.update(preset=iroh.preset_n0())
    else:
        opts.update(preset=iroh.preset_minimal(), bind_addr=address(listen),
                    relay_mode=iroh.RelayMode.disabled())
    service = await asyncio.wait_for(iroh.Endpoint.bind(iroh.EndpointOptions(**opts)), 35)
    try:
        if internet:
            await asyncio.wait_for(service.online(), 40)
        yield service
    finally:
        await service.close()


async def connect(service, channel, remote, *, internet):
    check(bool(remote) != internet, INVALID)
    routes = [] if internet else [address(remote)]
    destination = iroh.EndpointAddr(iroh.EndpointId.from_bytes(bytes.fromhex(channel)), None, routes)
    while True:
        try:
            conn = await service.connect(destination, ALPN)
            break
        except iroh.IrohError:
            if not internet:
                raise
            await asyncio.sleep(1)
    if conn.remote_id().to_bytes().hex() != channel or conn.alpn() != ALPN:
        conn.close(0, b"wrong endpoint")
        raise ValueError(INVALID)
    return conn


async def host(p, grant, display, approve, *, internet=False, listen=None):
    """Run only while the host's invitation window is open. Never bind its normal agent ID."""
    await preflight(p)
    join.refreshed(p, grant)
    channel = iroh.SecretKey.generate()
    target = governance.public(channel)
    async with endpoint(channel, internet=internet, listen=listen) as service:
        await preflight(p)
        secret = join.issue(p, grant, target, confirmed=True)
        ticket = join.bearer(secret)
        try:
            offer = join.pending(p, secret)["offer"]
            display(PREFIX + offer["project"]["id"] + "/" + target + "/" + secret, offer["expires"])
            session = asyncio.create_task(serve(p, service, offer, approve))
            try:
                # Another panel can revoke the link or change the roster while nobody connects.
                async with asyncio.timeout(max(0, offer["expires"] - time.time())):
                    while not session.done():
                        await asyncio.wait([session], timeout=1)
                        if not session.done():
                            maintenance.ready()
                            check(not p.paused() and any(
                                (p.get(name) or {}).get("offer", {}).get("ticket") == ticket
                                for name in (join.PENDING, join.DONE)
                            ), join.INVALID)
                    return session.result()
            except TimeoutError:
                if (p.get(join.DONE) or {}).get("offer", {}).get("ticket") == ticket:
                    return "unconfirmed"
                raise ValueError(join.INVALID) from None
            finally:
                session.cancel()
                await asyncio.gather(session, return_exceptions=True)
        finally:
            # Closing an older window must not revoke a newer invitation.
            if (p.get(join.PENDING) or {}).get("offer", {}).get("ticket") == ticket:
                join.revoke(p, ticket)


async def serve(p, service, offer, approve):
    step = await handle(p, service, offer)
    if step == "joined":
        return step
    # Keep answering the same authenticated applicant while the head reviews.
    # An abandoned request must never add an offline applicant after the fact.
    item = join.pending(p)
    choice = asyncio.create_task(approve(item))
    try:
        async with asyncio.timeout(None) as timer:
            def decided(task):
                if not task.cancelled() and timer is not None and not timer.expired():
                    # Limit the wait for the guest to reconnect after a decision.
                    timer.reschedule(asyncio.get_running_loop().time() + 40)

            choice.add_done_callback(decided)
            try:
                return await handle(p, service, offer, decision=(item, choice))
            finally:
                choice.remove_done_callback(decided)
                timer = None
    finally:
        choice.cancel()
        await asyncio.gather(choice, return_exceptions=True)


async def handle(p, service, offer, *, decision=None):
    while True:
        incoming = await service.accept_next()
        check(incoming is not None, OFFLINE)
        conn = None
        try:
            async with asyncio.timeout(12):
                conn = await (await incoming.accept()).connect()
                check(conn.alpn() == ALPN, INVALID)
                peer = conn.remote_id().to_bytes().hex()
                stream = await conn.accept_bi()
                payload = sync.decode(await stream.recv().read_to_end(4096))
                try:
                    secret = payload.get("ticket")
                    check(hmac.compare_digest(join.bearer(secret), offer["ticket"]), INVALID)
                    if decision and not decision[1].done() and set(payload) == {"ticket", "request"}:
                        # Polls carry the same signed application. No need to launch a
                        # provider CLI or rewrite the database on each waiting poll.
                        item = decision[0]
                        check(item["application"] == payload["request"]
                              and item["application"]["code"] == peer and p.get(join.PENDING) == item
                              and not p.paused(), INVALID)
                        await sync.write(stream, WAIT, final=True)
                        continue
                    await preflight(p)
                    if set(payload) == {"ticket"}:
                        check(join.pending(p, secret)["offer"] == offer, INVALID)
                        await sync.write(stream, encode({"offer": offer}), final=True)
                        continue
                    check(set(payload) == {"ticket", "request"}, INVALID)
                    result = join.submit(p, secret, payload["request"], peer)
                except (ValueError, KeyError, TypeError):
                    await sync.write(stream, REJECTED, final=True)
                    continue
                if result is None:
                    if decision is None:
                        await sync.write(stream, WAIT, final=True)
                        return "waiting"
                    item, choice = decision
                    check(item["application"] == payload["request"], INVALID)
                    result = join.decide(p, item, approve=choice.result() is True)
                    if result is None:
                        await sync.write(stream, DECLINED, final=True)
                        return "declined"
                await sync.write(stream, encode({"granted": result}))
                ack = await conn.accept_bi()
                receipt = await ack.recv().read_to_end(64)
                check(receipt == sync.digest(result).encode(), INVALID)
                await sync.write(ack, b"ok", final=True)
                return "joined"
        except (iroh.IrohError, TimeoutError, ValueError, UnicodeError, OSError):
            # A malformed or interrupted handshake neither grants access nor consumes a second seat.
            continue
        finally:
            if conn:
                conn.close(0, b"done")


async def preview(p, link, *, internet=False, listen=None, remote=None, expected_id=None):
    """Use a fresh endpoint for inspection. The profile ID stays local until approval."""
    project, channel, secret = parse(link, expected_id=expected_id)
    await preflight(p)
    check(not p.doc, join.INVALID)
    async with endpoint(iroh.SecretKey.generate(), internet=internet, listen=listen) as service:
        async with asyncio.timeout(40):
            conn = await connect(service, channel, remote, internet=internet)
            try:
                reply = sync.decode(await sync.exchange(conn, encode({"ticket": secret})))
            finally:
                conn.close(0, b"done")
    check(set(reply) == {"offer"}, INVALID)
    offer = join.validate(reply["offer"])
    check(offer["ticket"] == join.bearer(secret) and offer["channel"] == channel
          and offer["project"]["id"] == project, INVALID)
    return dict(join.preview(p, offer), internet=internet, listen=listen, remote=remote)


async def enroll(p, link, confirmed, waiting, *, internet=False, listen=None, remote=None):
    project, channel, secret = parse(link)
    await preflight(p)
    offer = confirmed["offer"]
    view = join.preview(p, offer)
    check(offer["ticket"] == join.bearer(secret) and offer["channel"] == channel
          and offer["project"]["id"] == project
          and confirmed == dict(view, internet=internet, listen=listen, remote=remote), INVALID)
    with p.connection_lock():
        request = join.apply(p, offer, confirmed=view)
        claim = {"offer": offer, "application": request}
        try:
            return await redeem(p, channel, secret, claim, waiting, internet, listen, remote)
        finally:
            with p.transaction():
                if p.get(join.CLAIM) == claim:
                    p.save(join.CLAIM, None)


async def redeem(p, channel, secret, claim, waiting, internet, listen, remote):
    offer, request = claim["offer"], claim["application"]
    async with endpoint(p.key, internet=internet, listen=listen) as service:
        async with asyncio.timeout(max(0, offer["expires"] - time.time())):
            pending = False
            failures = 0
            while True:
                maintenance.ready()
                if not pending or failures:
                    await preflight(p)
                check(not p.doc and p.get(join.CLAIM) == claim, INVALID)
                async with asyncio.timeout(45):
                    conn = await connect(service, channel, remote, internet=internet)
                    try:
                        try:
                            reply = await sync.exchange(conn, encode({"ticket": secret, "request": request}))
                        except (iroh.IrohError, OSError):
                            # The host may have committed the grant before its reply
                            # was lost. Retry only this authenticated application.
                            failures += 1
                            if failures > 2:
                                raise
                            await asyncio.sleep(.5)
                            continue
                        if reply == DECLINED:
                            return "declined"
                        if reply != WAIT:
                            data = sync.decode(reply)
                            check(set(data) == {"granted"}, join.INVALID)
                            await preflight(p)
                            join.finish(p, data["granted"])
                            try:
                                await asyncio.wait_for(sync.exchange(conn, sync.digest(p.doc).encode()), 5)
                            except (TimeoutError, iroh.IrohError, OSError):
                                pass  # The locally verified membership has already been saved.
                            return "joined"
                        failures = 0
                        if not pending:
                            waiting()
                            pending = True
                    finally:
                        conn.close(0, b"done")
                await asyncio.sleep(1.5)
