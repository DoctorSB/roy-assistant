#!/bin/bash
# Расшифровка всех видео в текущей папке и подпапках.
# Запуск из папки с видео:  caffeinate -i bash <проект>/pipeline/run.sh
# Тест на 5 файлах:         LIMIT=5 bash <проект>/pipeline/run.sh
# Повторный запуск пропускает уже готовые файлы.

SRC="$(pwd)"
OUT="${BEE_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"  # корень проекта: audio/ и venv/
WORK="$OUT/pipeline"               # рабочие файлы конвейера
LIMIT="${LIMIT:-0}"
MODEL="mlx-community/whisper-large-v3-turbo"

source "$OUT/venv/bin/activate" || { echo "Нет окружения $OUT/venv — сначала шаг 1 инструкции"; exit 1; }
command -v mlx_whisper >/dev/null || { echo "mlx_whisper не найден: выполните  source $OUT/venv/bin/activate && pip install mlx-whisper"; exit 1; }
[ -f "$WORK/prompt.txt" ] || { echo "Положите prompt.txt в $OUT/pipeline"; exit 1; }
PROMPT="$(cat "$WORK/prompt.txt")"
mkdir -p "$OUT/audio" "$WORK/transcripts" "$WORK/logs"
: > "$WORK/errors.log"
 
# --- 1. Список видео и их длительность -------------------------------------
LIST="$WORK/.list.tsv"; : > "$LIST"
echo "Считаю длительность видео..."
find "$SRC" -type f \( -iname '*.mp4' -o -iname '*.mov' -o -iname '*.mkv' -o -iname '*.avi' -o -iname '*.webm' -o -iname '*.m4v' -o -iname '*.wmv' -o -iname '*.flv' -o -iname '*.mts' -o -iname '*.3gp' \) | sort |
while IFS= read -r f; do
  d=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$f" < /dev/null | awk '{printf "%d", $1+0}')
  printf '%s\t%s\n' "${d:-0}" "$f" >> "$LIST"
done
 
name_of() { local rel="${1#"$SRC"/}"; rel="${rel%.*}"; echo "${rel//\//__}"; }
 
total_n=0; total_sec=0; done_sec=0
while IFS=$'\t' read -r d f; do
  total_n=$((total_n+1)); total_sec=$((total_sec+d))
  [ -s "$WORK/transcripts/$(name_of "$f").srt" ] && done_sec=$((done_sec+d))
done < "$LIST"
awk -v n="$total_n" -v t="$total_sec" -v d="$done_sec" 'BEGIN{printf "Видео: %d, записи: %.1f ч, уже расшифровано: %.1f ч\n", n, t/3600, d/3600}'
 
# --- 2. Прогресс-бар --------------------------------------------------------
bar() {  # done_sec total_sec elapsed session_sec file_i file_n
  awk -v d="$1" -v t="$2" -v e="$3" -v s="$4" -v i="$5" -v n="$6" '
  function hm(x){ return sprintf("%d:%02d", int(x/3600), int((x%3600)/60)) }
  BEGIN{
    p=(t>0)?d/t:0; w=30; f=int(p*w); b="";
    for(k=0;k<w;k++) b=b (k<f?"█":"░");
    printf "\n[%s] %3d%%  %.1f из %.1f ч | файл %d/%d | прошло %s", b, p*100, d/3600, t/3600, i, n, hm(e);
    if(s>0) printf " | осталось ~%s", hm((t-d)*e/s); else printf " | осталось: оценю после первого файла";
    printf "\n" }'
}
 
# --- 3. Обработка -----------------------------------------------------------
start=$(date +%s); sess_sec=0; i=0; processed=0; failed=0
while IFS=$'\t' read -r d f; do
  i=$((i+1))
  name="$(name_of "$f")"
  aud="$OUT/audio/$name.m4a"
  srt="$WORK/transcripts/$name.srt"
  log="$WORK/logs/$name.log"
  [ -s "$srt" ] && continue
  if [ "$LIMIT" -gt 0 ] && [ "$processed" -ge "$LIMIT" ]; then echo; echo "Достигнут LIMIT=$LIMIT"; break; fi
 
  bar "$done_sec" "$total_sec" "$(( $(date +%s) - start ))" "$sess_sec" "$i" "$total_n"
  echo "→ ${f#"$SRC"/} ($((d/60)) мин)"
 
  if [ ! -s "$aud" ]; then
    tmp="$OUT/audio/$name.part.m4a"
    if ffmpeg -nostdin -loglevel error -y -i "$f" -vn -ac 1 -ar 16000 -c:a aac -b:a 48k "$tmp" 2> "$log"; then
      mv "$tmp" "$aud"
    else
      rm -f "$tmp"; failed=$((failed+1))
      { echo "ffmpeg: ${f#"$SRC"/}"; tail -n 5 "$log"; echo; } >> "$WORK/errors.log"
      echo "  ✗ ошибка ffmpeg (подробности в errors.log)"; continue
    fi
  fi
 
  # mlx_whisper отрезает имя по последней точке («Урок 2. Тема» → «Урок 2.srt»),
  # поэтому пишем во временный файл и переименовываем сами
  tmpdir="$WORK/transcripts/.tmp"; rm -rf "$tmpdir"; mkdir -p "$tmpdir"
  # Whisper печатает каждую фразу с таймкодом — по нему считаем процент внутри файла
  PYTHONUNBUFFERED=1 mlx_whisper "$aud" --model "$MODEL" --language ru --output-format srt \
       --output-dir "$tmpdir" --output-name current --initial-prompt "$PROMPT" --verbose True < /dev/null 2> "$log" |
  awk -v d="$d" '/^\[[0-9]/{
      s=$0; sub(/^\[/,"",s); sub(/ -->.*/,"",s); n=split(s,a,":"); t=0; for(k=1;k<=n;k++) t=t*60+a[k];
      p=(d>0)?int(t*100/d):0; if(p>100)p=100;
      printf "\r  ⏳ %3d%%  %d:%02d из %d:%02d", p, int(t/60), int(t)%60, int(d/60), d%60; fflush() }
      END{ printf "\r%60s\r", "" }'
  rc=${PIPESTATUS[0]}
  [ "$rc" -eq 0 ] && [ -s "$tmpdir/current.srt" ] && mv "$tmpdir/current.srt" "$srt"
  if [ "$rc" -eq 0 ] && [ -s "$srt" ]; then
    echo "  ✓ готово"
    done_sec=$((done_sec+d)); sess_sec=$((sess_sec+d))
  else
    failed=$((failed+1))
    { echo "whisper: ${f#"$SRC"/}"; tail -n 5 "$log"; echo; } >> "$WORK/errors.log"
    echo "  ✗ ошибка whisper:"; tail -n 3 "$log" | sed 's/^/    /'
  fi
  processed=$((processed+1))
done < "$LIST"
 
bar "$done_sec" "$total_sec" "$(( $(date +%s) - start ))" "$sess_sec" "$i" "$total_n"
echo "Готово. Расшифровки: $WORK/transcripts"
[ "$failed" -gt 0 ] && echo "Ошибок: $failed — см. $WORK/errors.log"