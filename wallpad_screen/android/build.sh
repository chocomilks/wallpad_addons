#!/bin/sh
# 월패드 대기화면 APK 빌드 — Gradle 없이 SDK 도구만으로 (애드온 도커 빌드와 GitHub Actions 가 같이 씀).
#
#   ANDROID_HOME=/opt/android-sdk ./build.sh [출력경로]
#
# 필요: JDK 11+, $ANDROID_HOME/platforms/android-17/android.jar,
#       $ANDROID_HOME/build-tools/<BUILD_TOOLS>/{aapt2,d8,zipalign,apksigner}
# minSdk 17 이라 API 17 android.jar 로 컴파일한다(그 이후 API 를 실수로 쓰면 컴파일 에러).
# API 17 jar 에는 LambdaMetafactory·AutoCloseable 이 없으므로 람다·try-with-resources 금지.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-$HERE/build/wallpad-screen.apk}
: "${ANDROID_HOME:?ANDROID_HOME 을 지정하세요}"
BUILD_TOOLS=${BUILD_TOOLS:-34.0.0}
BT=$ANDROID_HOME/build-tools/$BUILD_TOOLS
JAR=${ANDROID_JAR:-$ANDROID_HOME/platforms/android-17/android.jar}
VC=$(sed -n 1p "$HERE/VERSION")
VN=$(sed -n 2p "$HERE/VERSION")

W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT

echo "== aapt2 link (version $VN / $VC)"
"$BT/aapt2" link -o "$W/base.apk" -I "$JAR" \
    --manifest "$HERE/AndroidManifest.xml" \
    --min-sdk-version 17 --target-sdk-version 17 \
    --version-code "$VC" --version-name "$VN"

echo "== javac"
mkdir -p "$W/classes"
find "$HERE/src" -name '*.java' > "$W/sources.txt"
javac -encoding UTF-8 -source 8 -target 8 -nowarn -Xlint:-options \
    -bootclasspath "$JAR" -classpath "$JAR" -d "$W/classes" @"$W/sources.txt"

echo "== d8"
mkdir -p "$W/dex"
find "$W/classes" -name '*.class' > "$W/classes.txt"
"$BT/d8" --release --min-api 17 --lib "$JAR" --output "$W/dex" @"$W/classes.txt"

echo "== package + sign"
cp "$W/base.apk" "$W/unsigned.apk"
(cd "$W/dex" && zip -q -j "$W/unsigned.apk" classes.dex)
"$BT/zipalign" -f 4 "$W/unsigned.apk" "$W/aligned.apk"
mkdir -p "$(dirname "$OUT")"
# minSdk 17 → apksigner 가 v1(JAR) 서명을 SHA-1 로 만든다 (Android 4.2 는 v1 만 확인)
"$BT/apksigner" sign --ks "$HERE/signing/wallpad-screen.p12" --ks-pass pass:wallpadscreen \
    --min-sdk-version 17 --out "$OUT" "$W/aligned.apk"
"$BT/apksigner" verify --min-sdk-version 17 "$OUT"
printf '%s\n%s\n' "$VC" "$VN" > "$OUT.version"
echo "== OK: $OUT ($(wc -c < "$OUT") bytes)"
