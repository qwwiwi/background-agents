# Уровень 1: сторож ресурсов

Скрипт без модели. Проверяет диск, память и загрузку. Работает на macOS и Linux. Токены не тратит.

```bash
# здоровая машина: строка quiet
./examples/01-resource-gate/resource-gate.sh

# имитация проблемы: строка WAKE
RESOURCE_FAKE_DISK_FREE_GB=1 ./examples/01-resource-gate/resource-gate.sh

# что получил бы агент, без tmux
RESOURCE_FAKE_DISK_FREE_GB=1 DRY_RUN=1 ./wake/event-wake.sh resources \
  examples/01-resource-gate/resource-gate.sh examples/01-resource-gate/prompt.txt
```

Диск будит сразу. Память и загрузка должны быть плохими два запуска подряд. Пороги лежат в `config.env`.

Свой сторож пишется так же. Он печатает `quiet: ...`, пока всё хорошо, и `WAKE: причина`, когда нужен агент. В строке `WAKE` не должно быть меняющихся чисел: по ней отсекаются повторы.
