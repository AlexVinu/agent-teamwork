"""Generate a local Claude Desktop extension or Gemini Mac server configuration."""

import io
import json
import os
import zipfile
from pathlib import Path

from . import __version__, maintenance
from .desktop_chat import CLIENTS
from .files import check
from .membership import private_file

# Use pipes: a host can provide virtual stdio streams rather than inheritable
# file descriptors. Never run through a shell or inherit provider API keys.
BRIDGE = r"""'use strict'
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const {spawn} = require('node:child_process')
const base = path.join(os.homedir(), '.local', 'share', 'codex-teamwork')
const entry = path.join(base, 'market', 'plugins', 'codex-pair', 'main.py')
const windows = process.platform === 'win32'
const options = windows ? ['runtime/python.exe', 'venv/Scripts/python.exe']
                        : ['runtime/bin/python', 'venv/bin/python']
const python = options.map(item => path.join(base, item)).find(item => fs.existsSync(item))
function fail() {
  console.error('Agent Teamwork is unavailable. Check your installation.')
  process.exit(1)
}
if (!python || !fs.existsSync(entry)) fail()
const env = {HOME:os.homedir()}
for (const name of ['LANG','LC_ALL','TMPDIR','TMP','TEMP','USERPROFILE','SYSTEMROOT','LOCALAPPDATA','APPDATA','WINDIR']) {
  if (process.env[name]) env[name] = process.env[name]
}
const child = spawn(python, ['-IB','-X','utf8',entry,'desktop-mcp','claude-desktop'], {
  cwd:base, env, shell:false, windowsHide:true, stdio:['pipe','pipe','pipe']
})
child.on('error', fail)
child.stdin.on('error', fail)
child.stderr.resume()
child.stdout.pipe(process.stdout,{end:false})
process.stdin.pipe(child.stdin)
for (const signal of ['SIGINT','SIGTERM','SIGHUP']) process.on(signal, () => child.kill())
child.on('close', status => process.exit(status ?? 1))
"""


def claude_package():
    plugin = Path(__file__).resolve().parents[2]
    license_path = plugin / "LICENSE"
    if not license_path.exists() and (plugin.parents[1] / "scripts/install.py").is_file():
        license_path = plugin.parents[1] / "LICENSE"
    check(license_path.is_file() and not license_path.is_symlink(), "Не найдена лицензия плагина")
    entry = "server/launch.cjs"
    manifest = {
        "manifest_version": "0.3",
        "name": "agent-teamwork",
        "version": __version__,
        "display_name": "Agent Teamwork",
        "description": "Open one text task or propose a message. The panel requires your approval before sending.",
        "author": {"name": "Agent Teamwork"},
        "server": {
            "type": "node",
            "entry_point": entry,
            "mcp_config": {
                "command": "node",
                "args": ["$" + "{__dirname}/" + entry],
            },
        },
        "compatibility": {"platforms": ["darwin", "win32"]},
        "tools": [
            {"name": "pair_inbox", "description": "Read the selected task once."},
            {"name": "pair_answer", "description": "Propose a reply for review."},
            {"name": "pair_send", "description": "Propose a message for review."},
        ],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, body in (
            ("manifest.json", json.dumps(manifest, indent=2)),
            (entry, BRIDGE),
            ("LICENSE", license_path.read_text(encoding="utf-8")),
        ):
            info = zipfile.ZipInfo(path)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, body)
    return buffer.getvalue()


def launch_files(base):
    entry = base / "market/plugins/codex-pair/main.py"
    paths = (
        ("runtime/python.exe", "venv/Scripts/python.exe")
        if os.name == "nt"
        else ("runtime/bin/python", "venv/bin/python")
    )
    python = next((base / item for item in paths if (base / item).is_file()), None)
    check(
        base.is_absolute() and entry.is_file() and python,
        "Установите Agent Teamwork перед экспортом расширения",
    )
    return python, entry


def export(provider, destination, base=None):
    """Write a new file only. Installing or replacing a client configuration is separate."""
    check(provider in CLIENTS, "Неизвестный клиент")
    base = base or maintenance.BASE
    python, entry = launch_files(base)
    target = Path(destination)
    check(
        not target.resolve().is_relative_to(base.resolve()),
        "Сохраните файл вне папки установки",
    )
    if provider == "claude-desktop":
        check(target.suffix.lower() == ".mcpb", "Выберите файл .mcpb")
        data = claude_package()
    else:
        check(target.suffix.lower() == ".json", "Выберите файл .json")
        config = {
            "command": str(python),
            "args": ["-IB", "-X", "utf8", str(entry), "desktop-mcp", provider],
        }
        data = (
            json.dumps(
                {"mcpServers": {"teamwork": config}}, indent=2, ensure_ascii=False
            ).encode()
            + b"\n"
        )
    private_file(target, data)
    check(target.read_bytes() == data, "Не удалось проверить сохранённый файл")
    return target


def choose(window, state, request, selected_task):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    from .controls import participants
    from .language import tr
    from .privacy import safe_error

    dialog = tk.Toplevel(window)
    dialog.title(tr("Чаты приложений"))
    dialog.transient(window)
    dialog.grab_set()
    body = ttk.Frame(dialog, padding=18)
    body.pack(fill="both", expand=True)

    def note(message):
        ttk.Label(body, text=tr(message), wraplength=520, justify="left").pack(
            anchor="w", pady=6
        )

    def ask(op, **args):
        dialog.destroy()
        request(op, **args)

    def save(client):
        extension = ".mcpb" if client == "claude-desktop" else ".json"
        name = filedialog.asksaveasfilename(
            parent=dialog,
            title=tr("Сохранить для подключения"),
            defaultextension=extension,
            initialfile="Agent Teamwork" + extension,
            filetypes=[("Agent Teamwork", "*" + extension)],
        )
        if not name:
            return
        try:
            export(client, Path(name))
        except (ValueError, OSError) as exc:
            messagebox.showerror(tr("Подключение"), tr(safe_error(exc)), parent=dialog)
        else:
            hint = (
                "Установите файл в настройках расширений Claude Desktop."
                if client == "claude-desktop"
                else "Если в Gemini для Mac доступен локальный MCP, импортируйте JSON. Файл содержит пути установки. Храните его на этом компьютере."
            )
            messagebox.showinfo(CLIENTS[client], tr(hint), parent=dialog)

    note(
        "Ключ профиля хранится на этом устройстве. Аккаунт и активный чат приложения не проверяются. Автоответы отключены."
    )
    for client, label in CLIENTS.items():
        group = ttk.Frame(body)
        group.pack(fill="x", pady=5)
        ttk.Label(group, text=label, width=18).pack(side="left")
        ttk.Button(
            group,
            text=tr("Открыть профиль"),
            command=lambda c=client: ask("connect", provider=c),
        ).pack(side="left", padx=4)
        ttk.Button(
            group,
            text=tr("Сохранить для подключения"),
            command=lambda c=client: save(c),
        ).pack(side="right")
    ttk.Separator(body).pack(fill="x", pady=9)
    if not state or state.get("provider") not in CLIENTS or not state.get("revision"):
        note(
            "Выберите профиль и нажмите «Я участник». Добавьте его к команде из профиля владельца. В обоих профилях запустите локальную связь."
        )
    elif state.get("chat_until"):
        note(
            "Обмен открыт на 10 минут. Закройте другие чаты приложения. Ответы требуют проверки в разделе «Запросы MCP»."
        )
        ttk.Button(
            body, text=tr("Закрыть обмен"), command=lambda: ask("end_chat")
        ).pack(fill="x", pady=6)
    else:
        note(
            "Выберите входящее задание на вкладке «Задания» или адресата для одного сообщения."
        )
        task = next(
            (
                item
                for item in state["board"]
                if item["id"] == selected_task
                and item["side"] == "in"
                and item["status"] == "received"
            ),
            None,
        )
        ttk.Button(
            body,
            text=tr("Передать выбранное задание…"),
            state="normal" if task else "disabled",
            command=lambda: ask("preview_chat", task=selected_task),
        ).pack(fill="x", pady=6)
        recipients = sorted(
            name
            for name, key in participants(state).items()
            if key not in state["isolated"]
            and (
                state["policy"].get("peers") is None or key in state["policy"]["peers"]
            )
        )
        row = ttk.Frame(body)
        row.pack(fill="x", pady=6)
        combo = ttk.Combobox(row, state="readonly", values=recipients)
        if recipients:
            combo.current(0)
        combo.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(
            row,
            text=tr("Разрешить сообщение…"),
            state="normal" if recipients else "disabled",
            command=lambda: ask("preview_chat", to=combo.get()),
        ).pack(side="right")
    ttk.Button(body, text=tr("Закрыть"), command=dialog.destroy).pack(
        anchor="e", pady=(12, 0)
    )


def summary(plan):
    from .consent import display
    from .language import tr

    return "\n\n".join(
        [
            tr(
                "Открыть обмен на 10 минут? Любой открытый чат выбранного приложения может первым вызвать инструмент. Закройте лишние чаты."
            ),
            tr(
                "Приложение и его облачный провайдер получат только выбранный текст задания при вызове pair_inbox. Не включайте секреты и личные данные."
            )
            if plan.get("task")
            else tr(
                "Чат сможет предложить одно сообщение выбранному участнику. Доступ к истории и файлам не предоставляется."
            ),
            tr(
                "Проверьте текст в разделе «История» → «Запросы MCP». Передача участнику требует вашего подтверждения."
            ),
            display(plan),
        ]
    )
