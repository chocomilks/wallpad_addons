# 1단계: 월패드 앱(APK) 빌드 — Android SDK 를 받아 android/build.sh 로 빌드 (처음 설치 시 몇 분 걸림)
FROM docker.io/library/eclipse-temurin:17-jdk-jammy AS apk
ARG CMDLINE_TOOLS=11076708
ARG BUILD_TOOLS=34.0.0
ENV ANDROID_HOME=/opt/android-sdk
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl unzip zip ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN mkdir -p $ANDROID_HOME/cmdline-tools \
 && curl -fsSL -o /tmp/ct.zip https://dl.google.com/android/repository/commandlinetools-linux-${CMDLINE_TOOLS}_latest.zip \
 && unzip -q /tmp/ct.zip -d $ANDROID_HOME/cmdline-tools \
 && mv $ANDROID_HOME/cmdline-tools/cmdline-tools $ANDROID_HOME/cmdline-tools/latest \
 && rm /tmp/ct.zip \
 && (yes | $ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager --licenses >/dev/null) \
 && $ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager "platforms;android-17" "build-tools;${BUILD_TOOLS}" >/dev/null
COPY android /src/android
RUN BUILD_TOOLS=${BUILD_TOOLS} sh /src/android/build.sh /out/wallpad-screen.apk

# 2단계: 애드온 (wallpad_meter 와 같은 베이스 — ssh 클라이언트 + 파이썬)
FROM docker.io/library/python:3.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 LANG=C.UTF-8
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY --from=apk /out /apk
COPY screen /screen
WORKDIR /
CMD ["python3", "-m", "screen.main"]
