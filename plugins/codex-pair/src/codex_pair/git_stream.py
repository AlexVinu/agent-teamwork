"""One foreground, mutually selected Git transfer over authenticated iroh streams."""

import asyncio

import iroh

from . import git_data as data, maintenance, synchronization as sync
from .agents import DESKTOP_CLIENTS
from .files import CODE, check
from .link import address, route
from .membership import encode

ALPN = b"agent-teamwork/git/1"
CHUNK = 64 * 1024
READY = b"ready:"
STORED = b"stored:"
NEED_BASE = b"need-base:"


def network(*, listen, internet, remote, sender):
    check(type(internet) is bool and type(sender) is bool and bool(listen) != internet,
          "Укажите локальный адрес или явно выберите интернет")
    check(bool(remote) == (sender and not internet), "Проверьте адрес исполнителя")
    return {"listen": address(listen) if listen else None, "internet": internet,
            "remote": address(remote) if remote else None, "sender": sender}


async def bind(p, options):
    args = {"secret_key": p.key.to_bytes(), "alpns": [ALPN]}
    if options["internet"]:
        args.update(preset=iroh.preset_n0())
    else:
        args.update(preset=iroh.preset_minimal(), bind_addr=options["listen"],
                    relay_mode=iroh.RelayMode.disabled())
    return await iroh.Endpoint.bind(iroh.EndpointOptions(**args))


async def connect(endpoint, options, peer):
    if options["sender"]:
        routes = [options["remote"]] if options["remote"] else []
        destination = iroh.EndpointAddr(iroh.EndpointId.from_bytes(bytes.fromhex(peer)), None, routes)
        return await endpoint.connect(destination, ALPN)
    incoming = await endpoint.accept_next()
    check(incoming is not None, "Приём остановлен")
    return await (await incoming.accept()).connect()


def receipt(header):
    return data.digest(encode(header)).encode()


def missing_message(intent):
    option = "без --since" if "since" in intent else "с --complete"
    return "У получателя нет общей базы. Согласуйте полную передачу " + option


async def send(conn, intent, header, payload, guard, *, on_ready=None):
    guard()
    response = await sync.exchange(conn, encode(intent))
    check(response != NEED_BASE + receipt(intent), missing_message(intent))
    check(response == READY + receipt(intent), "Получатель не подтвердил задачу и состав")
    guard()
    if on_ready:
        on_ready()
    response = await sync.exchange(conn, encode(header))
    guard()
    if response == STORED + receipt(header):
        return header, 0
    check(response == READY + receipt(header), "Получатель не подтвердил данные")
    stream = await conn.open_bi()
    writer = stream.send()
    for pos in range(0, len(payload), CHUNK):
        guard()
        await writer.write_all(payload[pos:pos + CHUNK])
    guard()
    await writer.finish()
    ack = await stream.recv().read_to_end(96)
    check(ack == STORED + receipt(header), "Перепроверьте доставку")
    guard()
    return header, len(payload)


async def acknowledge(stream, header):
    writer = stream.send()
    await writer.write_all(STORED + receipt(header))
    await writer.finish()
    await writer.stopped()


async def receive(conn, intent, check_header, persist, guard, *, need_base=False):
    first = await conn.accept_bi()
    incoming = sync.decode(await first.recv().read_to_end(4096))
    guard()
    check(encode(incoming) == encode(intent), "Другой проект, получатель или задание")
    if need_base:
        writer = first.send()
        await writer.write_all(NEED_BASE + receipt(intent))
        await writer.finish()
        await writer.stopped()
        raise ValueError(missing_message(intent))
    await sync.write(first, READY + receipt(intent))
    second = await conn.accept_bi()
    header = sync.decode(await second.recv().read_to_end(128 * 1024))
    guard()
    if check_header(header):
        await acknowledge(second, header)
        return header, 0
    await sync.write(second, READY + receipt(header))
    stream = await conn.accept_bi()
    reader = stream.recv()
    buffer = bytearray()
    while True:
        guard()
        raw = await reader.read(min(CHUNK, header["size"] + 1 - len(buffer)))
        if not raw:
            break
        buffer.extend(raw)
        check(len(buffer) <= header["size"], "Слишком много данных")
    guard()
    check(len(buffer) == header["size"] and data.digest(buffer) == header["sha256"],
          "Передача неполная или повреждена")
    await persist(header, bytes(buffer))
    await acknowledge(stream, header)
    return header, len(buffer)


async def exchange(p, peer, options, operation, guard, *, seconds=120):
    """No parallel service, background jobs, discovery in direct mode or alternate recipients."""
    check(p.provider not in DESKTOP_CLIENTS, "Для обмена нужен локальный профиль связи")
    check(CODE.fullmatch(peer) and peer != p.code and peer in p.team, "Неизвестный участник")
    await p.verify()
    maintenance.ready()
    guard()
    with p.connection_lock():
        endpoint = await asyncio.wait_for(bind(p, options), seconds)
        try:
            async with asyncio.timeout(seconds):
                guard()
                conn = await connect(endpoint, options, peer)
                try:
                    check(conn.remote_id().to_bytes().hex() == peer and conn.alpn() == ALPN,
                          "Участник или протокол не совпал")
                    await p.verify()
                    header, transferred = await operation(conn)
                    return {"route": route(conn), "bytes": header["size"], "sha256": header["sha256"],
                            "transferred": transferred, "replayed": transferred == 0}
                finally:
                    conn.close(0, b"done")
        finally:
            await endpoint.close()


async def delivery(p, op, args, confirmed, *, prepare, intent, guard, validate, persist, note=None):
    """Use one consent boundary for tasks, results, accepted versions and independent reviews."""
    changed = "Передача изменилась. Проверьте заново"
    with p.transaction():
        plan, raw = prepare(p, op, args)
        if confirmed is None:
            return plan, None
        check(plan == confirmed, changed)
        expected = intent(p, plan)

    def verify():
        guard(p, plan)

    async def store(header, payload):
        await p.verify()
        persist(p, plan, header, payload)

    async def run(conn):
        if raw is not None:
            # Authorization may have changed while connecting. Re-read all local input.
            with p.transaction():
                current, payload = prepare(p, op, args)
                check(current == confirmed and payload == raw, changed)
            before = (lambda: note(p, plan, False)) if note else None
            return await send(conn, expected, plan["header"], raw, verify, on_ready=before)
        return await receive(conn, expected, lambda h: validate(p, plan, h), store, verify,
                             need_base=plan.get("need_base", False))

    result = await exchange(p, plan["peer"], plan["network"], run, verify)
    if raw is not None and note:
        note(p, plan, True)
    return plan, result
