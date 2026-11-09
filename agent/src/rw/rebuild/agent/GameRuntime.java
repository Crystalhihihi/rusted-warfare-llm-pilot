package rw.rebuild.agent;

import com.corrodinggames.rts.gameFramework.l;
import java.util.LinkedHashMap;
import java.util.Map;

final class GameRuntime implements MatchProvider {
    private final boolean allowMultiplayer;
    private NdjsonServer server;
    private GameCommands commands;
    private volatile GameTickObject tickObject;
    private java.lang.reflect.Field logicQueueField;
    private volatile String matchId;
    private Object activeMap;
    private Object localTeam;
    private long matchCounter;
    private long currentSeq;
    private int lastTick = -1;
    private int lastGameMs = -1;
    private long lastSnapshotSecond = Long.MIN_VALUE;
    private long seenConnectionVersion = -1;
    private boolean mapDirty = true;

    GameRuntime() {
        this(false);
    }

    GameRuntime(boolean allowMultiplayer) {
        this.allowMultiplayer = allowMultiplayer;
    }

    void attach(NdjsonServer server) {
        this.server = server;
        this.commands = new GameCommands(this);
    }

    @Override
    public String currentMatchId() {
        return matchId;
    }

    @Override
    public boolean multiplayerAllowed() {
        return allowMultiplayer;
    }

    long currentSeq() {
        return currentSeq;
    }

    NdjsonServer server() {
        return server;
    }

    void start() {
        Thread thread = new Thread(new Runnable() {
            @Override
            public void run() {
                bootstrapLoop();
            }
        }, "rw-rebuild-bootstrap");
        thread.setDaemon(true);
        thread.start();
    }

    private void bootstrapLoop() {
        while (true) {
            try {
                ensureTickScheduled();
            } catch (Throwable failure) {
                Log.error("bootstrap failed", failure);
            }
            try {
                Thread.sleep(250);
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                return;
            }
        }
    }

    private void ensureTickScheduled() throws Exception {
        if (server == null) {
            return;
        }
        l engine = l.B();
        if (engine == null) {
            return;
        }
        java.util.concurrent.ConcurrentLinkedQueue<Runnable> queue = logicQueue(engine);
        synchronized (this) {
            if (tickObject != null && tickObject.attachedAndCurrent(engine, queue)) {
                return;
            }
            if (tickObject != null) {
                tickObject.stop();
            }
            tickObject = new GameTickObject(this, engine, queue);
            queue.offer(tickObject);
            Log.info("game-thread callback scheduled");
        }
    }

    @SuppressWarnings("unchecked")
    private java.util.concurrent.ConcurrentLinkedQueue<Runnable> logicQueue(l engine) throws Exception {
        if (logicQueueField == null) {
            logicQueueField = Class.forName("com.corrodinggames.rts.game.i").getDeclaredField("k");
            logicQueueField.setAccessible(true);
        }
        Object queue = logicQueueField.get(engine);
        if (!(queue instanceof java.util.concurrent.ConcurrentLinkedQueue)) {
            throw new IllegalStateException("game logic queue has an unexpected type");
        }
        return (java.util.concurrent.ConcurrentLinkedQueue<Runnable>) queue;
    }

    void tickCallbackStopped(GameTickObject callback) {
        if (tickObject == callback) {
            tickObject = null;
        }
    }

    void onGameTick() {
        l engine = l.B();
        if (engine == null) {
            return;
        }
        try {
            if (!synchronizeMatch(engine)) {
                return;
            }
            commands.observe(engine);
            emitState(engine);
            drainCommands(engine);
            lastTick = engine.bx;
            lastGameMs = engine.by;
        } catch (Throwable failure) {
            Log.error("game tick failed", failure);
        }
    }

    private boolean synchronizeMatch(l engine) {
        if (engine.bL == null || engine.bs == null) {
            if (activeMap != null) {
                commands.reset(engine, "match_ended");
                activeMap = null;
                localTeam = null;
                matchId = null;
                currentSeq = 0;
                lastTick = -1;
                lastGameMs = -1;
                mapDirty = true;
            }
            return false;
        }
        boolean changed = activeMap == null || activeMap != engine.bL || localTeam != engine.bs
            || engine.bx < lastTick || engine.by < lastGameMs;
        if (!changed) {
            return true;
        }
        commands.reset(engine, "match_changed");
        activeMap = engine.bL;
        localTeam = engine.bs;
        matchCounter++;
        matchId = "match-" + matchCounter;
        currentSeq = 1;
        lastSnapshotSecond = Long.MIN_VALUE;
        mapDirty = true;
        Map<String, Object> event = new LinkedHashMap<String, Object>();
        event.put("type", "match");
        event.put("match_id", matchId);
        event.put("seq", Long.valueOf(currentSeq));
        event.put("game_s", Long.valueOf(gameSeconds(engine)));
        event.put("game_ms", Integer.valueOf(engine.by));
        event.put("tick", Integer.valueOf(engine.bx));
        event.put("cleared", new String[]{"request_ids", "pending_commands", "delegation"});
        server.send(Json.write(event));
        return true;
    }

    private void emitState(l engine) {
        long connection = server.connectionVersion();
        boolean connectionChanged = connection != seenConnectionVersion;
        if (server.hasClient() && (mapDirty || connectionChanged)) {
            currentSeq++;
            try {
                server.send(StateSnapshots.map(engine, matchId, currentSeq));
            } catch (Throwable failure) {
                Map<String, Object> error = new LinkedHashMap<String, Object>();
                error.put("type", "map");
                error.put("complete", Boolean.FALSE);
                error.put("match_id", matchId);
                error.put("seq", Long.valueOf(currentSeq));
                error.put("error", "map_observation_failed");
                server.send(Json.write(error));
                Log.error("map observation failed", failure);
            }
            mapDirty = false;
            lastSnapshotSecond = Long.MIN_VALUE;
        }
        long gameS = gameSeconds(engine);
        if (server.hasClient() && (connectionChanged || gameS != lastSnapshotSecond)) {
            currentSeq++;
            server.send(StateSnapshots.snapshot(engine, matchId, currentSeq,
                commands.delegatedIds()));
            lastSnapshotSecond = gameS;
        }
        seenConnectionVersion = connection;
    }

    private void drainCommands(l engine) {
        for (int i = 0; i < 128; i++) {
            NdjsonServer.InboundLine line = server.poll();
            if (line == null) {
                return;
            }
            commands.handle(engine, line);
        }
    }

    void malformed(l engine, String error, String matchAtRead) {
        receipt(null, engine, "failed", 0, error, null, matchAtRead);
    }

    void receipt(CommandRequest request, l engine, String stage, int acceptedCount,
        String error, Map<String, Object> detail) {
        receipt(request, engine, stage, acceptedCount, error, detail, matchId);
    }

    void receipt(CommandRequest request, l engine, String stage, int acceptedCount,
        String error, Map<String, Object> detail, String receiptMatch) {
        Map<String, Object> line = new LinkedHashMap<String, Object>();
        line.put("type", "receipt");
        line.put("request_id", request == null ? null : request.requestId);
        line.put("task_id", request == null ? null : request.taskId);
        line.put("actor", request == null ? null : request.actor);
        line.put("verb", request == null ? null : request.verb);
        line.put("match_id", receiptMatch);
        line.put("stage", stage);
        line.put("game_s", Long.valueOf(gameSeconds(engine)));
        line.put("game_ms", Integer.valueOf(engine.by));
        line.put("tick", Integer.valueOf(engine.bx));
        line.put("base_seq", request == null ? null : Long.valueOf(request.baseSeq));
        line.put("valid_until", request == null ? null : Long.valueOf(request.validUntil));
        line.put("accepted_count", Integer.valueOf(acceptedCount));
        if (error != null) {
            line.put("error", error);
        }
        if (detail != null) {
            line.put("detail", detail);
        }
        server.send(Json.write(line));
    }

    static long gameSeconds(l engine) {
        return Math.max(0, engine.by) / 1000L;
    }
}
