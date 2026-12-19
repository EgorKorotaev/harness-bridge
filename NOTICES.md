# Build and test notes · Сборка и проверки

[MITNC-1.0](LICENSE) grants MIT-style permissions subject to the exclusion of Anthropic and related parties defined in Section 2. Earlier releases retain their original terms. Include the license and third-party notices when distributing builds. The release packages use the same source revision on both platforms. Third-party components retain their own licenses.

## Build

Use an x86-64 [uv-managed CPython](https://docs.astral.sh/uv/concepts/python-versions/) 3.13 environment prepared according to the README. Run `python scripts/build_release.py` from this environment on each target OS. On Windows install Rust and Cargo for the optional tray. The project includes src/tray/Cargo.lock and pyproject.toml. Builds copy the runtime from the selected interpreter. The build performs an isolated startup check before creating an archive and SHA-256 digest in dist.

Для сборки запустите `scripts/build_release.py` из окружения Python 3.13, установленного через uv. Сборка выполняется отдельно на каждой ОС. В Windows потребуется Cargo для трея. Архивы включают Python и библиотеки моста. Клиенты, модели, Telegram-токен и Agent Voice в поставку не входят.

## Components

| Component | Terms and source |
|---|---|
| CPython and its runtime | [PSF terms](https://docs.python.org/3/license.html), runtime LICENSE.txt and [standalone builds](https://github.com/astral-sh/python-build-standalone) |
| Mistune 3.4.0 | [BSD-3-Clause](https://github.com/lepture/mistune), installed dist-info licenses |
| psutil 7.2.2 | [BSD-3-Clause](https://github.com/giampaolo/psutil), installed dist-info license |
| pywin32 312, Windows | [pywin32](https://github.com/mhammond/pywin32) license files in dist-info |
| windows-sys, windows-targets, Windows tray | [Microsoft windows-rs](https://github.com/microsoft/windows-rs), MIT or Apache-2.0 |
| OpenSSL | [Apache-2.0 and upstream notices](https://github.com/openssl/openssl/blob/master/LICENSE.txt) |

## Verification boundaries

Local development runs use disposable test profiles. The Telegram test transport simulates delivery and failures. Ubuntu under WSL exercises Linux binaries, client queues and file permissions. These checks do not establish the behavior of a remote host that terminates user processes at SSH logout. Confirm packaging, real Telegram delivery, older Telegram clients, the Windows desktop session and remote logout before public distribution.

Для разработки использовались отдельные тестовые профили и имитация Telegram. Проверка Linux под WSL охватывает программы, очереди клиентов и файловые права. На отдельном сервере нужно проверить выход из последней SSH-сессии. Перед публичным распространением проверьте доставку в Telegram, мобильный интерфейс и запуск из интерактивного сеанса Windows.
