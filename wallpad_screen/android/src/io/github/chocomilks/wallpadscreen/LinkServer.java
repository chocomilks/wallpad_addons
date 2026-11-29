package io.github.chocomilks.wallpadscreen;

import android.util.Log;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;

/**
 * 월패드 안에서만 열리는 소켓 서버 (127.0.0.1 고정 — 단지망 쪽 10.9.x.x 에는 열지 않는다).
 * 애드온은 SSH 터널 → 망고 adb forward → 여기로 붙는다. 한 번에 클라이언트 하나만 받는다.
 *
 * 프로토콜: 한 줄에 JSON 하나 (UTF-8, '\n' 구분)
 *   애드온 → 앱: hello{token}, snap{data}, patch{data}, ping, ack{id,ok,msg}
 *   앱 → 애드온: hello{ver,visible}, visible{on}, cmd{id,do}, pong
 * hello 의 token 이 맞기 전에는 다른 메시지를 받지 않는다(같은 기기의 다른 앱 차단용).
 */
final class LinkServer implements Runnable {
    interface Handler {
        /** 인증된 연결에서 받은 메시지. 리더 스레드에서 불린다. */
        void onMessage(JSONObject msg);

        void onConnected(boolean connected);

        String token();

        JSONObject helloReply();
    }

    static final String TAG = "WallpadScreen";
    static final int PORT = 18765;
    private static final int MAX_LINE = 256 * 1024;

    private final Handler handler;
    private volatile boolean running = true;
    private ServerSocket server;
    private Socket client;
    private BufferedWriter out;

    LinkServer(Handler handler) {
        this.handler = handler;
    }

    @Override
    public void run() {
        while (running) {
            try {
                ServerSocket ss = new ServerSocket();
                ss.setReuseAddress(true);
                ss.bind(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), PORT), 2);
                synchronized (this) {
                    server = ss;
                }
                Log.i(TAG, "listening on 127.0.0.1:" + PORT);
                while (running) {
                    final Socket s = ss.accept();
                    s.setTcpNoDelay(true);
                    replaceClient(s);
                    new Thread(new Runnable() {
                        @Override
                        public void run() {
                            serve(s);
                        }
                    }, "ws-client").start();
                }
            } catch (IOException e) {
                if (running) {
                    Log.w(TAG, "server error, retry in 3s: " + e);
                    sleep(3000);
                }
            } finally {
                closeServer();
            }
        }
    }

    void stop() {
        running = false;
        closeServer();
        replaceClient(null);
    }

    /** 연결돼 있으면 보내고, 아니면 버린다(애드온이 다시 붙으면 hello 로 상태를 다시 맞춘다). */
    boolean send(JSONObject msg) {
        BufferedWriter w;
        synchronized (this) {
            w = out;
        }
        if (w == null) {
            return false;
        }
        try {
            synchronized (w) {
                w.write(msg.toString());
                w.write('\n');
                w.flush();
            }
            return true;
        } catch (IOException e) {
            Log.w(TAG, "send failed: " + e);
            return false;
        }
    }

    private void serve(Socket s) {
        boolean authed = false;
        try {
            BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream(), "UTF-8"));
            BufferedWriter w = new BufferedWriter(new OutputStreamWriter(s.getOutputStream(), "UTF-8"));
            s.setSoTimeout(15_000); // hello 대기
            String line;
            while ((line = in.readLine()) != null) {
                if (line.length() == 0) {
                    continue;
                }
                if (line.length() > MAX_LINE) {
                    Log.w(TAG, "line too long, drop client");
                    break;
                }
                JSONObject msg;
                try {
                    msg = new JSONObject(line);
                } catch (Exception e) {
                    Log.w(TAG, "bad json: " + e);
                    continue;
                }
                if (!authed) {
                    String want = handler.token();
                    if (!"hello".equals(msg.optString("t"))
                            || want.length() == 0 || !want.equals(msg.optString("token"))) {
                        Log.w(TAG, "auth failed");
                        break;
                    }
                    authed = true;
                    s.setSoTimeout(45_000); // ping 이 10초마다 오므로 넉넉히
                    synchronized (this) {
                        if (client == s) {
                            out = w;
                        }
                    }
                    JSONObject hi = handler.helloReply();
                    hi.put("t", "hello");
                    send(hi);
                    handler.onConnected(true);
                    continue;
                }
                handler.onMessage(msg);
            }
        } catch (Exception e) {
            Log.i(TAG, "client closed: " + e);
        } finally {
            boolean wasCurrent;
            synchronized (this) {
                wasCurrent = client == s;
                if (wasCurrent) {
                    client = null;
                    out = null;
                }
            }
            closeQuietly(s);
            if (authed && wasCurrent) {
                handler.onConnected(false);
            }
        }
    }

    private void replaceClient(Socket s) {
        Socket old;
        synchronized (this) {
            old = client;
            client = s;
            out = null;
        }
        if (old != null) {
            closeQuietly(old);
            handler.onConnected(false); // 새 클라이언트가 인증하면 다시 true
        }
    }

    private synchronized void closeServer() {
        if (server != null) {
            try {
                server.close();
            } catch (IOException ignored) {
            }
            server = null;
        }
    }

    private static void closeQuietly(Socket s) {
        try {
            s.close();
        } catch (IOException ignored) {
        }
    }

    private static void sleep(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
        }
    }
}
