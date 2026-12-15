# Contributing to Harness Bridge

[Report a bug](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=01-bug.yml) · [Suggest an idea](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=02-idea.yml) · [Open a pull request](https://github.com/EgorKorotaev/harness-bridge/compare)

You can help with one example. Tell us where you expected a reply to go and where it went. For a missed button press, tell us what changed after the first tap and how long you waited. English and Russian are both welcome.

Leave out tokens, pairing codes, chat IDs, private messages and file paths. Issues are public. If a security concern involves private information, use GitHub’s private vulnerability reporting option when available.

### Sending a change

1. [Set up the source tree](README.md#from-source). For a new client, start with the [adapter guide](HARNESS-GUIDE.md#add-an-adapter-in-source).
2. Keep the patch focused. Add a test and update the English and Russian instructions if behavior changes.
3. Run `python -m unittest discover` from your project environment. Tell us which OS and client you tried, what you simulated and what you could verify.

## Как помочь

Если пришлось нажать кнопку дважды, расскажите, что произошло после первого нажатия и сколько вы ждали. Если ответ ушёл в другой диалог, опишите, на какое сообщение вы отвечали. Можно [сообщить об ошибке](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=01-bug.yml) или [предложить идею](https://github.com/EgorKorotaev/harness-bridge/issues/new?template=02-idea.yml) по-русски. Обсуждения открыты. Уберите токены, коды привязки, ID, личные сообщения и пути к файлам.

Для правки подготовьте [окружение](README.ru.md#из-исходников), добавьте тест и обновите инструкции на обоих языках. Запустите `python -m unittest discover`. В описании укажите ОС, клиент и что удалось проверить. Отметьте, использовали ли вы реального бота или имитацию.
