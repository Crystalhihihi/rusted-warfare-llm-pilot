package rw.rebuild.agent;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentLinkedQueue;

final class NdjsonServer {
    static final class InboundLine {
        final String text;
        final String matchId;

        InboundLine(String text, String matchId) {
            this.text = text;
            this.matchId = matchId;
        }
    }

    private static final class Client {
        final Socket socket;
        final ConcurrentLinkedQueue<String> outbound = new ConcurrentLinkedQueue<String>();
        volatile boolean closed;

        Client(Socket socket) {
            this.socket = socket;
        }
    }

    private final int port;
    private final MatchProvider runtime;
    private final ConcurrentLinkedQueue<InboundLine> inbound = new ConcurrentLinkedQueue<InboundLine>();
    private ServerSocket server;
    private Client active;
    private long connectionVersion;

    NdjsonServer(int port, MatchProvider runtime) {
        this.port = port;
        this.runtime = runtime;
    }

    synchronized boolean start() {
        try {
            server = new ServerSocket(port, 1, InetAddress.getByName("127.0.0.1"));
        } catch (IOException failure) {
            Log.error("cannot bind 127.0.0.1:" + port, failure);
            return false;
        }
        Thread accept = daemon("rw-rebuild-accept", new Runnable() {
            @Override
            public void run() {
                acceptLoop();
            }
        });
        accept.start();
        return true;
    }

    synchronized long connectionVersion() {
        return connectionVersion;
    }

    synchronized boolean hasClient() {
        return active != null && !active.closed;
    }

    InboundLine poll() {
        return inbound.poll();
    }

    void send(String line) {
        Client client;
        synchronized (this) {
            client = active;
        }
        if (client != null && !client.closed) {
            client.outbound.offer(line);
        }
    }

    private void acceptLoop() {
        while (true) {
            try {
                Socket socket = server.accept();
                socket.setTcpNoDelay(true);
                if (!activate(socket)) {
                    reject(socket);
                    continue;
                }
                Client client;
                synchronized (this) {
                    client = active;
                }
                startClientThreads(client);
            } catch (Throwable failure) {
                Log.error("accept failed", failure);
                sleep(250);
            }
        }
    }

    private synchronized boolean activate(Socket socket) {
        if (active != null && !active.closed) {
            return false;
        }
        active = new Client(socket);
        connectionVersion++;
        return true;
    }

    private void startClientThreads(final Client client) {
        send(Json.write(hello()));
        daemon("rw-rebuild-reader", new Runnable() {
            @Override
            public void run() {
                readLoop(client);
            }
        }).start();
        daemon("rw-rebuild-writer", new Runnable() {
            @Override
            public void run() {
                writeLoop(client);
            }
        }).start();
    }

    private Map<String, Object> hello() {
        Map<String, Object> hello = new LinkedHashMap<String, Object>();
        hello.put("type", "hello");
        hello.put("protocol", Integer.valueOf(1));
        hello.put("time_unit", "game_seconds");
        hello.put("coordinate_unit", "grid");
        hello.put("required", Arrays.asList("request_id", "task_id", "actor", "verb",
            "created_game_s", "valid_until", "base_seq", "payload"));
        hello.put("verbs", Arrays.asList("delegate", "move", "build", "train", "upgrade"));
        hello.put("receipt_stages", Arrays.asList("received", "accepted", "failed"));
        hello.put("accepted_means", "observed engine waypoint or action queue entry; never completion");
        hello.put("multiplayer_allowed", Boolean.valueOf(runtime.multiplayerAllowed()));
        return hello;
    }

    private void readLoop(Client client) {
        try {
            BufferedReader reader = new BufferedReader(new InputStreamReader(
                client.socket.getInputStream(), StandardCharsets.UTF_8));
            String line;
            while (!client.closed && (line = reader.readLine()) != null) {
                if (line.length() > 65536) {
                    line = "{\"type\":\"oversize_command\"}";
                }
                inbound.offer(new InboundLine(line, runtime.currentMatchId()));
            }
        } catch (Throwable ignored) {
        } finally {
            close(client);
        }
    }

    private void writeLoop(Client client) {
        try {
            OutputStream output = client.socket.getOutputStream();
            while (!client.closed) {
                String line = client.outbound.poll();
                if (line == null) {
                    sleep(25);
                    continue;
                }
                output.write((line + "\n").getBytes(StandardCharsets.UTF_8));
                output.flush();
            }
        } catch (Throwable ignored) {
        } finally {
            close(client);
        }
    }

    private synchronized void close(Client client) {
        if (client.closed) {
            return;
        }
        client.closed = true;
        try {
            client.socket.close();
        } catch (IOException ignored) {
        }
        if (active == client) {
            active = null;
            connectionVersion++;
        }
    }

    private void reject(Socket socket) {
        try {
            Map<String, Object> error = new LinkedHashMap<String, Object>();
            error.put("type", "error");
            error.put("error", "single_writer_active");
            socket.getOutputStream().write((Json.write(error) + "\n").getBytes(StandardCharsets.UTF_8));
            socket.getOutputStream().flush();
        } catch (IOException ignored) {
        } finally {
            try {
                socket.close();
            } catch (IOException ignored) {
            }
        }
    }

    private static Thread daemon(String name, Runnable runnable) {
        Thread thread = new Thread(runnable, name);
        thread.setDaemon(true);
        return thread;
    }

    private static void sleep(long milliseconds) {
        try {
            Thread.sleep(milliseconds);
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        }
    }
}
