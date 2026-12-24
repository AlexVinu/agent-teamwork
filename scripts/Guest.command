#!/bin/sh
# One temporary Agent Teamwork guest. This launcher installs nothing.
set -eu
umask 077
export PATH="/usr/bin:/bin:/usr/sbin:/sbin"
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
cd "$here"
if [ "$(uname -s)-$(uname -m)" != Darwin-arm64 ] || [ ! -t 0 ] || [ ! -t 1 ]; then
    echo 'Требуется Терминал на Mac с Apple Silicon.' >&2
    exit 1
fi
found=
for place in /Applications "$HOME/Applications" "$HOME/Desktop"; do
    for folder in "$place/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS" "$place/Codex.app/Contents/Resources"; do
        if [ -x "$folder/codex" ] && /usr/bin/codesign --verify --strict -R '=anchor apple generic and certificate leaf[subject.OU] = "2DC432GLL2"' "$folder/codex"; then
            found="$folder"
            break 2
        fi
    done
done
if [ -z "$found" ]; then
    echo 'Не найден подписанный OpenAI клиент в ChatGPT.app или Codex.app. Запуск остановлен.' >&2
    exit 1
fi
export PATH="$found:$PATH"
echo 'Agent Teamwork · временная проверка. Ничего не устанавливается.'
echo 'Нужен только открытый идентификатор второго участника из 64 символов.'
echo 'Не вводите сюда коды входа, пароли, закрытые ключи или токены.'
printf 'Открытый идентификатор пригласившего · '
IFS= read -r host
case "$host" in *[!0-9a-f]*|'') exit 1 ;; esac
[ "${#host}" -eq 64 ] || exit 1
echo '0 — только связь. 1–3 — до указанного числа задач через вашу подписку Codex.'
printf 'Лимит, по умолчанию 0 · '
IFS= read -r attempts
case "$attempts" in '') attempts=0 ;; 0|1|2|3) ;; *) exit 1 ;; esac
printf 'Показать в конце локальную сводку без ключей и сообщений? [yes/N] · '
IFS= read -r answer
set --
if [ "$answer" = yes ]; then set -- --report; fi
exec "$here/runtime/bin/python3.13" -IB "$here/plugins/codex-pair/main.py" device-check --guest "$host" --attempts "$attempts" --minutes 60 "$@"
