package rw.rebuild.agent;

import com.corrodinggames.rts.gameFramework.l;
import java.util.concurrent.ConcurrentLinkedQueue;

final class GameTickObject implements Runnable {
    private final GameRuntime runtime;
    private final l engine;
    private final ConcurrentLinkedQueue<Runnable> logicQueue;
    private boolean logicPhase = true;
    private volatile boolean stopped;
    private volatile int lastRunTick;
    private volatile long lastRunAt;

    boolean attachedAndCurrent(l candidate, ConcurrentLinkedQueue<Runnable> candidateQueue) {
        boolean activeRecently = System.currentTimeMillis() - lastRunAt < 1000L;
        return engine == candidate && logicQueue == candidateQueue
            && (lastRunTick == candidate.bx || activeRecently);
    }

    void stop() {
        stopped = true;
    }

    GameTickObject(GameRuntime runtime, l engine, ConcurrentLinkedQueue<Runnable> logicQueue) {
        this.runtime = runtime;
        this.engine = engine;
        this.logicQueue = logicQueue;
        this.lastRunTick = engine.bx;
        this.lastRunAt = System.currentTimeMillis();
    }

    @Override
    public void run() {
        if (stopped) {
            runtime.tickCallbackStopped(this);
            return;
        }
        lastRunTick = engine.bx;
        lastRunAt = System.currentTimeMillis();
        try {
            if (logicPhase) {
                runtime.onGameTick();
            }
        } catch (Throwable failure) {
            Log.error("game-thread callback failed", failure);
        }
        if (stopped) {
            runtime.tickCallbackStopped(this);
            return;
        }
        try {
            if (logicPhase) {
                logicPhase = false;
                engine.a(this);
            } else {
                logicPhase = true;
                logicQueue.offer(this);
            }
        } catch (Throwable failure) {
            Log.error("game-thread callback scheduling failed", failure);
            runtime.tickCallbackStopped(this);
        }
    }
}
