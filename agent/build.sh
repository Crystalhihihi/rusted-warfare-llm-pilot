#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -W)"
GAME_DIR="${GAME_DIR:-D:/SteamLibrary/steamapps/common/Rusted Warfare}"
OUT_JAR="${OUT_JAR:-$ROOT/dist/rw-rebuild-agent.jar}"
CP="$GAME_DIR/game-lib.jar;$GAME_DIR/libs/*"

cd "$ROOT"
test -f "$GAME_DIR/game-lib.jar"
rm -rf "$ROOT/classes"
mkdir -p "$ROOT/classes" "$(dirname "$OUT_JAR")" "$ROOT/logs"

while IFS= read -r source; do
  test -n "$source"
  test -f "$ROOT/$source"
done < "$ROOT/sources.txt"

javac --release 8 -Xlint:-options -encoding UTF-8 -cp "$CP" -d "$ROOT/classes" @"$ROOT/sources.txt"
rm -f "$OUT_JAR"
jar cfm "$OUT_JAR" "$ROOT/manifest.txt" -C "$ROOT/classes" .

while IFS= read -r source; do
  class="$ROOT/classes/${source#src/}"
  class="${class%.java}.class"
  test -s "$class"
  if test "$ROOT/$source" -nt "$class"; then
    echo "stale class: $class" >&2
    exit 1
  fi
  if test "$class" -nt "$OUT_JAR"; then
    echo "jar is older than class: $class" >&2
    exit 1
  fi
done < "$ROOT/sources.txt"

jar tf "$OUT_JAR" | grep -qx "rw/rebuild/agent/Agent.class"
javap -classpath "$OUT_JAR" -public rw.rebuild.agent.Agent >/dev/null
sha256sum "$OUT_JAR"
echo "OK: $OUT_JAR"
