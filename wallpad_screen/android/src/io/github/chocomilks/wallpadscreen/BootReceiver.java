package io.github.chocomilks.wallpadscreen;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** 월패드 재부팅 뒤 서비스 자동 시작 (저장된 token 그대로 사용). */
public final class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context c, Intent i) {
        if (Intent.ACTION_BOOT_COMPLETED.equals(i.getAction())) {
            c.startService(new Intent(c, ScreenService.class));
        }
    }
}
