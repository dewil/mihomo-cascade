#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

install_updater() {
  local dest="${DESTDIR:-}"
  local src="${SOURCE_DIR:-$SCRIPT_DIR}"
  local units_dir="${dest}/etc/systemd/system"
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "ОШИБКА: updater требует systemd." >&2
    return 1
  fi
  if ! install -d -m 755 "${dest}/usr/local/sbin" "$units_dir"; then
    return 1
  fi
  if ! install -m 755 "${src}/usr/local/sbin/mihomo-update" "${dest}/usr/local/sbin/mihomo-update"; then
    return 1
  fi
  local unit
  for unit in mihomo-update.service mihomo-update.timer; do
    if ! install -m 644 "${src}/etc/systemd/system/${unit}" "${units_dir}/${unit}"; then
      return 1
    fi
  done
  if ! systemctl daemon-reload; then
    echo "ОШИБКА: daemon-reload после установки updater не выполнен." >&2
    return 1
  fi
  echo "  -> updater установлен; выбор включения таймера сохранен"
}

# Как и scheduler, эти шаги используют SOURCE_DIR и DESTDIR до проверки root
# и скачиваний. Явные проверки нужны и при вызове функции через `|| exit $?`.
install_scripts() {
  local dest="${DESTDIR:-}"
  local src="${SOURCE_DIR:-$SCRIPT_DIR}"
  local scripts_dir="${dest}/usr/local/sbin"
  if [ ! -d "$scripts_dir" ]; then
    if ! install -d -m 755 "$scripts_dir"; then
      echo "ОШИБКА: не удалось создать каталог скриптов ${scripts_dir}." >&2
      return 1
    fi
  fi
  local script
  for script in mihomo-build-config mihomo-refresh check-route mihomo-api; do
    if ! install -m 755 "${src}/usr/local/sbin/${script}" "${scripts_dir}/${script}"; then
      echo "ОШИБКА: не удалось установить скрипт ${script}." >&2
      return 1
    fi
  done
  echo "  -> скрипты установлены в ${scripts_dir}/"
}

install_state() {
  local dest="${DESTDIR:-}"
  local src="${SOURCE_DIR:-$SCRIPT_DIR}"
  local state_dir="${dest}/var/lib/mihomo"
  local units_dir="${dest}/etc/systemd/system"
  # Владельца mihomo назначит systemd через StateDirectory перед ExecStartPre.
  # В песочнице системный пользователь не нужен, службу здесь не запускаем.
  if ! install -d -m 750 "$state_dir"; then
    echo "ОШИБКА: не удалось создать каталог состояния ${state_dir}." >&2
    return 1
  fi
  if ! install -d -m 755 "$units_dir"; then
    echo "ОШИБКА: не удалось создать каталог юнитов ${units_dir}." >&2
    return 1
  fi
  if ! install -m 644 "${src}/etc/systemd/system/mihomo.service" "${units_dir}/mihomo.service"; then
    echo "ОШИБКА: не удалось установить mihomo.service." >&2
    return 1
  fi
  if [ -z "$dest" ]; then
    if ! systemctl daemon-reload; then
      echo "ОШИБКА: systemctl daemon-reload не отработал после установки mihomo.service." >&2
      return 1
    fi
  fi
  echo "  -> каталог состояния ${state_dir} и mihomo.service установлены"
}

# Шаг планировщика обновления: пара systemd-юнитов вместо прежнего /etc/cron.d.
#
# Почему функция и почему в самом начале файла. Шаг обязан быть проверяемым без
# установки в систему: тесты (tests/scheduler-install.sh) зовут его отдельно,
# `install.sh --step scheduler`, без прав root и без скачиваний. Разбор этого
# аргумента идет до всего остального - до определения архитектуры и до проверки
# root, иначе шаг не выполнить на машине, где нет ни того, ни другого.
#
# DESTDIR - префикс всех путей файловой системы на этом шаге. Пустой при боевой
# установке, каталог песочницы в тестах: боевой /etc при прогоне тестов не
# трогается вовсе.
# Шаг планировщика отдельной функцией: его зовет и обычная установка, и
# `install.sh --step scheduler` - режим для тестов и для доустановки на уже
# развернутой ноде. На чистой машине этим режимом планировщик поднимать не надо:
# сам /usr/local/sbin/mihomo-refresh ставится шагом 5, и без него таймер будет
# исправно запускать несуществующую команду раз в две минуты.
install_scheduler() {
  local dest="${DESTDIR:-}"
  local src="${SOURCE_DIR:-$SCRIPT_DIR}"
  local units_dir="${dest}/etc/systemd/system"
  local cron_legacy="${dest}/etc/cron.d/mihomo-refresh"

  # Без systemd ставить планировщик некуда, и молчаливое продолжение тут
  # недопустимо: ровно так стоял home-server - файл расписания на месте, демона
  # нет, конфиг заморожен месяц, а установка отрапортовала успех.
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "ОШИБКА: systemctl не найден, systemd в системе нет - планировщик обновления поставить некуда." >&2
    return 1
  fi

  # Каждая файловая операция проверяется явно, и это не перестраховка. Функция
  # вызывается как `install_scheduler || exit $?`, а bash в таком контексте
  # снимает errexit со ВСЕГО ее тела: без проверок проваленное копирование
  # доезжает до строки успеха, шаг возвращает 0, и установщик рапортует о
  # планировщике, которого нет. Ровно тот тихий отказ, ради которого фича.
  if ! install -d -m 755 "${units_dir}"; then
    echo "ОШИБКА: не удалось создать каталог юнитов ${units_dir} - планировщик не установлен. Прежнее расписание cron.d не тронуто." >&2
    return 1
  fi
  local unit
  for unit in mihomo-refresh.service mihomo-refresh.timer; do
    if ! install -m 644 "${src}/etc/systemd/system/${unit}" "${units_dir}/${unit}"; then
      echo "ОШИБКА: не удалось уложить юнит ${unit} в ${units_dir} - планировщик не установлен. Прежнее расписание cron.d не тронуто." >&2
      return 1
    fi
  done

  if ! systemctl daemon-reload; then
    echo "ОШИБКА: systemctl daemon-reload не отработал; юниты уложены в ${units_dir}, таймер не поднят. Прежнее расписание cron.d не тронуто - обновление на ноде продолжает работать по нему." >&2
    return 1
  fi
  if ! systemctl enable --now mihomo-refresh.timer; then
    echo "ОШИБКА: не удалось включить и запустить mihomo-refresh.timer; юниты уложены в ${units_dir}, прежнее расписание cron.d не тронуто." >&2
    return 1
  fi
  # enable --now не перезапускает уже активный таймер, поэтому на обновлении
  # новое расписание вступило бы в силу только после перезагрузки машины.
  if ! systemctl restart mihomo-refresh.timer; then
    echo "ОШИБКА: mihomo-refresh.timer не перезапустился с новым расписанием; юниты уложены в ${units_dir}, прежнее расписание cron.d не тронуто." >&2
    return 1
  fi

  # Спрашиваем систему о фактическом состоянии, а не печатаем успех по факту
  # того, что команды были отданы: прежний шаг выглядел одинаково на машине, где
  # обновление работает, и на машине, где его не будет никогда.
  if ! systemctl is-enabled mihomo-refresh.timer >/dev/null 2>&1; then
    echo "ОШИБКА: mihomo-refresh.timer не включен в автозагрузку (systemctl is-enabled) - после перезагрузки нода обновляться не будет. Юниты уложены в ${units_dir}, прежнее расписание cron.d не тронуто." >&2
    return 1
  fi
  if ! systemctl is-active mihomo-refresh.timer >/dev/null 2>&1; then
    echo "ОШИБКА: mihomo-refresh.timer не активен (systemctl is-active) - нода не обновляется прямо сейчас. Юниты уложены в ${units_dir}, прежнее расписание cron.d не тронуто." >&2
    return 1
  fi

  # Расписание для итоговой строки читаем из уложенного юнита, а не печатаем
  # константой: константа верна ровно до первой правки таймера и после нее врет
  # молча - сообщение выглядит одинаково и когда расписание то, что обещано, и
  # когда оно другое. Читаем файл, а не `systemctl show`: файл - это то, что мы
  # только что положили, и он одинаково доступен на боевой машине и в песочнице
  # тестов с подставным корнем. Цена решения названа честно: drop-in, лежащий в
  # /etc/systemd/system/mihomo-refresh.timer.d/, таким чтением не виден - у нас
  # их нет, а появятся - строку придется брать у systemd.
  #
  # Читаем ДО снятия cron: не разобрали юнит - выходим с ошибкой, а старое
  # расписание при этом еще на месте.
  local timer_file="${units_dir}/mihomo-refresh.timer"
  local oncal delay schedule jitter
  oncal="$(sed -n 's/^[[:space:]]*OnCalendar=[[:space:]]*//p' "${timer_file}" 2>/dev/null | tail -n1)"
  delay="$(sed -n 's/^[[:space:]]*RandomizedDelaySec=[[:space:]]*//p' "${timer_file}" 2>/dev/null | tail -n1)"
  case "${oncal}" in
    '') echo "ОШИБКА: в уложенном ${timer_file} не нашлось OnCalendar - расписание неизвестно, и рапортовать о нем нечем. Юниты уложены, таймер поднят, прежнее расписание cron.d не тронуто." >&2
        return 1 ;;
    # Только строгая форма '*:0/N', где N - целое до конца строки. Шаблон
    # '*:0/'[0-9]* принимал и '*:0/2:30' (каждая четная минута на 30-й секунде)
    # и печатал "раз в 2:30 мин" - формально похоже на правду, а по смыслу
    # неверно. Остальные календарные выражения уходят в буквальный вывод ниже.
    '*:0/'[0-9]*)
        n="${oncal#'*:0/'}"
        case "${n}" in
          *[!0-9]*) schedule="по расписанию ${oncal}" ;;
          *)        schedule="раз в ${n} мин" ;;
        esac ;;
    *) schedule="по расписанию ${oncal}" ;;
  esac
  case "${delay}" in
    '')      jitter="" ;;
    *min)    jitter=" со случайной задержкой до ${delay%min} мин" ;;
    *s)      jitter=" со случайной задержкой до ${delay%s} с" ;;
    *[0-9])  jitter=" со случайной задержкой до ${delay} с" ;;
    *)       jitter=" со случайной задержкой ${delay}" ;;
  esac

  # Прежнее расписание снимается ТОЛЬКО здесь - после того, как таймер проверен
  # живым. Порядок не косметический: если снять cron раньше и споткнуться на
  # любой из проверок выше, нода останется вообще без планировщика, то есть в
  # состоянии хуже, чем до запуска установщика. Пока проверки не прошли, старый
  # cron продолжает обновлять ноду.
  #
  # Но "откатом сводится к бездействию" этот порядок называть нельзя, и раньше
  # комментарий здесь именно так и говорил. Путь, на котором это неверно: enable
  # уже прошел, а до сюда шаг не дошел (оборвали, упала проверка расписания) -
  # тогда на ноде остаются ОБА планировщика, и окно двух планировщиков висит,
  # пока человек не вмешается. Само по себе это не гонка за файлы: и таймер, и
  # старый крон зовут mihomo-refresh под одним локом /run/mihomo-refresh.lock
  # (см. ExecStart в mihomo-refresh.service), поэтому одновременных прогонов не
  # будет - будут лишние запуски вдвое чаще задуманного.
  #
  # Трогаем ровно свой файл - в crontab пользователя root мы никогда не писали,
  # и удалять чужие записи по совпадению имени не будем.
  if [ -e "${cron_legacy}" ]; then
    # Провал удаления - не мелочь: таймер уже поднят, и молчаливое продолжение
    # оставило бы на ноде два планировщика разом. Об этом надо сказать человеку
    # ненулевым кодом, а не строкой "снят прежний cron", которой шаг раньше
    # отвечал независимо от исхода rm.
    if ! rm -f "${cron_legacy}"; then
      echo "ОШИБКА: не удалось снять прежний ${cron_legacy#"$dest"} - таймер уже включен, и на ноде сейчас ДВА планировщика: обновление пойдет чаще задуманного, а прогоны будут делить временные файлы. Удалите файл вручную." >&2
      return 1
    fi
    echo "  -> снят прежний ${cron_legacy#"$dest"} (его заменил таймер)"

    # systemd-cron может оставить сгенерированный юнит после удаления источника.
    # Ищем не имя: схема именования принадлежит чужому генератору. Живое
    # подтверждение с ноды ru 09.09.2026 - там висит юнит
    # cron-hiddify_daily-root-f878d0e8fcda11f73bdd60de31e7aa74.timer, то есть
    # с хешем вместо ожидаемого суффикса -0; проверка по имени ответила бы
    # "чисто" на машине, где юнит остался. SourcePath - свидетельство о
    # происхождении, а имя нужно только чтобы человек понял, какой юнит остался.
    #
    # Один вызов на все юниты, а не show по каждому: перебор 371 юнита на живой
    # ноде занимает 7,8 с против 0,5 с у пакетного запроса.
    local cron_source=/etc/cron.d/mihomo-refresh
    local units_dump leftover_units
    if ! units_dump="$(systemctl show '*' -p Id -p SourcePath --no-pager 2>/dev/null)"; then
      # Ошибка перечисления - это незнание, а не подтверждение отсутствия.
      # Установку не отменяем: таймер работает, но обещать человеку, что
      # старого планировщика нет, мы не вправе.
      echo "ПРЕДУПРЕЖДЕНИЕ: не удалось перечислить systemd-юниты после снятия ${cron_source}; наличие сгенерированного юнита неизвестно." >&2
    else
      leftover_units="$(printf '%s\n' "${units_dump}" | awk -v src="${cron_source}" '
        /^Id=/        { id = substr($0, 4); next }
        /^SourcePath=/ { if (id != "" && substr($0, 12) == src) print id; id = ""; next }
      ')"
      if [ -n "${leftover_units}" ]; then
        while read -r leftover_unit; do
          [ -n "${leftover_unit}" ] || continue
          echo "ПРЕДУПРЕЖДЕНИЕ: остался systemd-юнит ${leftover_unit}, порожденный снятым ${cron_source}; на ноде сейчас ДВА планировщика. Юнит автоматически не снимаем." >&2
        done <<< "${leftover_units}"
      fi
    fi

  fi

  echo "  -> планировщик: systemd timer, ${schedule}${jitter}"
}

if [ "${1:-}" = "--step" ]; then
  case "${2:-}" in
    scripts) install_scripts || exit $?; exit 0 ;;
    state) install_state || exit $?; exit 0 ;;
    scheduler) install_scheduler || exit $?; exit 0 ;;
    updater) install_updater || exit $?; exit 0 ;;
    *) echo "Неизвестный шаг: ${2:-<пусто>} (известны: scripts, state, scheduler, updater)" >&2; exit 1 ;;
  esac
fi

MIHOMO_VERSION="v1.19.25"
GITHUB_REPO="${GITHUB_REPO:-dewil/mihomo-cascade}"
GITHUB_REF="${GITHUB_REF:-main}"
INSTALL_SUBDIR="${INSTALL_SUBDIR:-}"
ARCH=$(uname -m)
case "$ARCH" in
  x86_64)  ARCH_DL="amd64" ;;
  aarch64) ARCH_DL="arm64" ;;
  *)       echo "Unsupported arch: $ARCH"; exit 1 ;;
esac

# Релиз mihomo для amd64 собран под микроархитектуру x86-64-v3 (AVX2, BMI2, FMA).
# На процессоре ниже этого уровня бинарь не стартует вовсе: "This program can only
# be run on AMD64 processors with v3 microarchitecture support", и systemd уходит
# в бесконечный рестарт. Для таких машин upstream публикует сборку -compatible.
# Всплыло на домашней ноде (Celeron J1900, x86-64-v2); на серверных CPU не видно.
supports_x86_64_v3() {
  local ldso
  for ldso in /lib64/ld-linux-x86-64.so.2 /lib/x86_64-linux-gnu/ld-linux-x86-64.so.2; do
    [ -x "$ldso" ] || continue
    # glibc 2.33+ перечисляет поддерживаемые уровни в --help
    if "$ldso" --help 2>/dev/null | grep -q 'x86-64-v3 (supported)'; then
      return 0
    fi
    if "$ldso" --help 2>/dev/null | grep -q 'x86-64-v[0-9] (supported)'; then
      return 1   # ld.so ответил, но v3 в списке нет
    fi
  done
  # Старая glibc: решаем по флагам CPU - три из набора v3 достаточно показательны
  grep -qw avx2 /proc/cpuinfo && grep -qw bmi2 /proc/cpuinfo && grep -qw fma /proc/cpuinfo
}

if [ "$ARCH_DL" = "amd64" ] && ! supports_x86_64_v3; then
  ARCH_DL="amd64-compatible"
fi

TMP_FETCH=""

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root (sudo)."
  exit 1
fi

# Режим установки: fresh (с нуля) или update (на уже развёрнутый mihomo-cascade).
# Детект автоматический: если /etc/mihomo/subscription.url уже непустой — это update.
# Можно форсировать через MIHOMO_INSTALL_MODE=fresh|update.
MODE="${MIHOMO_INSTALL_MODE:-}"
if [ -z "$MODE" ]; then
  if [ -s /etc/mihomo/subscription.url ]; then
    MODE="update"
  else
    MODE="fresh"
  fi
fi
case "$MODE" in
  fresh|update) ;;
  *) echo "Unknown MIHOMO_INSTALL_MODE: $MODE (expected fresh|update)"; exit 1 ;;
esac
echo "=== Режим установки: ${MODE} ==="

# Capture before any installation writes. Lost subscription.url or forced fresh
# must not silently opt an existing installation back into code updates.
UPDATER_NEW_INSTALL=1
for existing in /usr/local/sbin/mihomo-build-config /etc/systemd/system/mihomo.service /var/lib/mihomo-updater /usr/local/sbin/mihomo-update; do
  if [ -e "$existing" ] || [ -L "$existing" ]; then
    UPDATER_NEW_INSTALL=0
  fi
done

NOLOGIN_BIN="$(command -v nologin || true)"
if [ -z "$NOLOGIN_BIN" ]; then
  if [ -x /usr/sbin/nologin ]; then
    NOLOGIN_BIN="/usr/sbin/nologin"
  elif [ -x /sbin/nologin ]; then
    NOLOGIN_BIN="/sbin/nologin"
  else
    echo "nologin binary not found."
    exit 1
  fi
fi

cleanup() {
  if [ -n "$TMP_FETCH" ]; then
    rm -rf "$TMP_FETCH"
  fi
}
trap cleanup EXIT

build_raw_base_url() {
  local base="https://raw.githubusercontent.com/${GITHUB_REPO}/${GITHUB_REF}"
  if [ -n "${INSTALL_SUBDIR}" ] && [ "${INSTALL_SUBDIR}" != "." ]; then
    base="${base}/${INSTALL_SUBDIR}"
  fi
  echo "${base}"
}

fetch_from_github() {
  local rel="$1"
  local dst="$2"
  local base
  base="$(build_raw_base_url)"
  curl -fsSL "${base}/${rel}" -o "${dst}"
  if [ ! -s "${dst}" ]; then
    echo "Downloaded file is empty: ${rel}" >&2
    exit 1
  fi
}

prepare_source_dir() {
  if [ -d "${SCRIPT_DIR}/etc/mihomo" ] && [ -d "${SCRIPT_DIR}/usr/local/sbin" ]; then
    echo "  -> using local files from ${SCRIPT_DIR}" >&2
    echo "${SCRIPT_DIR}"
    return
  fi
  TMP_FETCH="$(mktemp -d)"
  mkdir -p "${TMP_FETCH}/etc/mihomo" "${TMP_FETCH}/etc/systemd/system" "${TMP_FETCH}/usr/local/sbin"

  fetch_from_github "etc/mihomo/config.base.yaml" "${TMP_FETCH}/etc/mihomo/config.base.yaml"
  fetch_from_github "etc/mihomo/subscription.url" "${TMP_FETCH}/etc/mihomo/subscription.url"
  fetch_from_github "etc/mihomo/routing-rules.url" "${TMP_FETCH}/etc/mihomo/routing-rules.url"
  fetch_from_github "etc/mihomo/routing-rules.yaml" "${TMP_FETCH}/etc/mihomo/routing-rules.yaml"
  fetch_from_github "etc/mihomo/iso3166_alpha2.txt" "${TMP_FETCH}/etc/mihomo/iso3166_alpha2.txt"
  fetch_from_github "etc/mihomo/local-rules.yaml" "${TMP_FETCH}/etc/mihomo/local-rules.yaml"
  fetch_from_github "etc/systemd/system/mihomo.service" "${TMP_FETCH}/etc/systemd/system/mihomo.service"
  fetch_from_github "etc/systemd/system/mihomo-refresh.service" "${TMP_FETCH}/etc/systemd/system/mihomo-refresh.service"
  fetch_from_github "etc/systemd/system/mihomo-refresh.timer" "${TMP_FETCH}/etc/systemd/system/mihomo-refresh.timer"
  fetch_from_github "etc/systemd/system/mihomo-update.service" "${TMP_FETCH}/etc/systemd/system/mihomo-update.service"
  fetch_from_github "etc/systemd/system/mihomo-update.timer" "${TMP_FETCH}/etc/systemd/system/mihomo-update.timer"
  fetch_from_github "usr/local/sbin/mihomo-update" "${TMP_FETCH}/usr/local/sbin/mihomo-update"
  fetch_from_github "usr/local/sbin/mihomo-build-config" "${TMP_FETCH}/usr/local/sbin/mihomo-build-config"
  fetch_from_github "usr/local/sbin/mihomo-refresh" "${TMP_FETCH}/usr/local/sbin/mihomo-refresh"
  fetch_from_github "usr/local/sbin/check-route" "${TMP_FETCH}/usr/local/sbin/check-route"
  fetch_from_github "usr/local/sbin/mihomo-api" "${TMP_FETCH}/usr/local/sbin/mihomo-api"

  chmod 755 "${TMP_FETCH}/usr/local/sbin/mihomo-build-config" "${TMP_FETCH}/usr/local/sbin/mihomo-refresh" "${TMP_FETCH}/usr/local/sbin/check-route" "${TMP_FETCH}/usr/local/sbin/mihomo-api"
  local source_suffix="/"
  if [ -n "${INSTALL_SUBDIR}" ] && [ "${INSTALL_SUBDIR}" != "." ]; then
    source_suffix="/${INSTALL_SUBDIR}/"
  fi
  echo "  -> files fetched from GitHub: ${GITHUB_REPO}@${GITHUB_REF}${source_suffix}" >&2
  echo "${TMP_FETCH}"
}

SOURCE_DIR="$(prepare_source_dir)"

echo "=== 1. Скачиваем mihomo ${MIHOMO_VERSION} (${ARCH_DL}) ==="
INSTALLED_VERSION=""
if [ -x /usr/local/bin/mihomo ]; then
  INSTALLED_VERSION="$(/usr/local/bin/mihomo -v 2>/dev/null | head -1 | grep -oE 'v[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
fi
if [ "$INSTALLED_VERSION" = "$MIHOMO_VERSION" ]; then
  echo "  -> /usr/local/bin/mihomo уже ${MIHOMO_VERSION}, пропускаем"
else
  TMP=$(mktemp -d)
  curl -fsSL "https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VERSION}/mihomo-linux-${ARCH_DL}-${MIHOMO_VERSION}.gz" \
    -o "${TMP}/mihomo.gz"
  gunzip "${TMP}/mihomo.gz"
  install -m 755 "${TMP}/mihomo" /usr/local/bin/mihomo
  rm -rf "$TMP"
  echo "  -> /usr/local/bin/mihomo установлен (${INSTALLED_VERSION:-нет} -> ${MIHOMO_VERSION})"
fi

echo "=== 2. Создаём пользователя mihomo ==="
if ! id mihomo &>/dev/null; then
  useradd -r -s "$NOLOGIN_BIN" -d /etc/mihomo mihomo
  echo "  -> пользователь mihomo создан"
else
  echo "  -> пользователь mihomo уже существует"
fi

echo "=== 3. Копируем конфигурацию ==="
install -d -o root -g mihomo -m 750 /etc/mihomo
install -d -o root -g mihomo -m 750 /etc/mihomo/providers

# Файлы из репо (источник правды) — затираем всегда:
for f in config.base.yaml iso3166_alpha2.txt local-rules.yaml; do
  install -o root -g mihomo -m 640 "${SOURCE_DIR}/etc/mihomo/${f}" "/etc/mihomo/${f}"
done

# Пользовательские файлы — кладём только в fresh-режиме, иначе оставляем как есть:
if [ "$MODE" = "fresh" ]; then
  for f in subscription.url routing-rules.url routing-rules.yaml; do
    install -o root -g mihomo -m 640 "${SOURCE_DIR}/etc/mihomo/${f}" "/etc/mihomo/${f}"
  done
  echo "  -> конфиги скопированы в /etc/mihomo/"
else
  echo "  -> repo-managed файлы обновлены, пользовательские (subscription.url, routing-rules.*) сохранены"
fi

echo "=== 4. Скачиваем GeoIP базу ==="
if [ ! -f /etc/mihomo/geoip.metadb ]; then
  curl -fsSL "https://github.com/MetaCubeX/meta-rules-dat/releases/download/latest/geoip.metadb" \
    -o /etc/mihomo/geoip.metadb
  echo "  -> geoip.metadb скачан"
else
  echo "  -> geoip.metadb уже есть"
fi

echo "=== 5. Устанавливаем скрипты ==="
install_scripts

if [ "$MODE" = "fresh" ]; then
  echo "=== 6. Запрашиваем ссылки у пользователя ==="
  read -r -p "Введите ссылку на подписку (subscription.url): " SUBSCRIPTION_URL
  if [ -z "${SUBSCRIPTION_URL}" ]; then
    echo "Пустая ссылка на подписку. Установка прервана."
    exit 1
  fi
  printf '%s\n' "${SUBSCRIPTION_URL}" > /etc/mihomo/subscription.url

  read -r -p "Введите ссылку на обновление маршрутов (routing-rules.url): " ROUTING_RULES_URL
  if [ -z "${ROUTING_RULES_URL}" ]; then
    echo "Пустая ссылка на маршруты. Установка прервана."
    exit 1
  fi
  printf '%s\n' "${ROUTING_RULES_URL}" > /etc/mihomo/routing-rules.url
  chown root:mihomo /etc/mihomo/subscription.url /etc/mihomo/routing-rules.url
  chmod 640 /etc/mihomo/subscription.url /etc/mihomo/routing-rules.url
  echo "  -> ссылки сохранены в /etc/mihomo/"
else
  echo "=== 6. Пропускаем запрос ссылок (режим update) ==="
fi

echo "=== 7. Устанавливаем systemd-сервис ==="
install_state

echo "=== 8. Устанавливаем планировщик обновления ==="
# Ошибка шага роняет установку (set -e): нода без планировщика не обновляется,
# и узнать об этом по выводу установщика раньше было нельзя.
install_scheduler
install_updater

echo "=== 9. Запускаем ==="
systemctl enable mihomo
if [ "$MODE" = "fresh" ]; then
  systemctl start mihomo
  echo "  -> mihomo запущен и включён в автозагрузку"
else
  # Юнит пропускает отказ сборщика, чтобы нода поднялась после перезагрузки.
  # Ручное обновление так не должно: отказ виден сразу, работающий mihomo цел.
  if ! /usr/local/sbin/mihomo-build-config; then
    echo "  -> сборщик отказал, mihomo НЕ перезапущен и работает на прежнем конфиге" >&2
    exit 1
  fi
  systemctl restart mihomo
  echo "  -> mihomo перезапущен с новыми скриптами/конфигом"
fi

if [ "$MODE" = "fresh" ] && [ "$UPDATER_NEW_INSTALL" = 1 ]; then
  if [ "$GITHUB_REPO" = "dewil/mihomo-cascade" ] && [ "$GITHUB_REF" = "main" ] && { [ -z "$INSTALL_SUBDIR" ] || [ "$INSTALL_SUBDIR" = "." ]; }; then
    /usr/local/sbin/mihomo-update enable --accept-current
  else
    echo "  -> custom repo/ref: canonical main updater не включен; ручной выбор: mihomo-update enable --accept-current"
  fi
fi

if [ -f /var/lib/mihomo-updater/state.json ] && [ "$UPDATER_NEW_INSTALL" = 0 ]; then
  # A full manual installation may replace the tracked builder. Do not silently
  # adopt its bytes or reset the updater's rollback/rejection history.
  echo "  -> если builder изменился, проверьте mihomo-update status и явно примите новую версию: sudo mihomo-update rebaseline --accept-current"
fi

echo ""
echo "Готово! Проверка: systemctl status mihomo"
echo "Логи:    journalctl -u mihomo -f"
echo "API:     curl http://127.0.0.1:9090"
