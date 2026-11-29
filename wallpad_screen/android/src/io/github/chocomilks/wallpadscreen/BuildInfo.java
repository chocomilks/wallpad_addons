package io.github.chocomilks.wallpadscreen;

import android.content.Context;

final class BuildInfo {
    private BuildInfo() {
    }

    static int versionCode(Context c) {
        try {
            return c.getPackageManager().getPackageInfo(c.getPackageName(), 0).versionCode;
        } catch (Exception e) {
            return 0;
        }
    }
}
