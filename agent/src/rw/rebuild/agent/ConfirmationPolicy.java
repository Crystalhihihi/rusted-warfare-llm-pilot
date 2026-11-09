package rw.rebuild.agent;

final class ConfirmationPolicy {
    private static final long GRACE_MS = 2000L;

    private ConfirmationPolicy() {
    }

    static long deadline(long submittedGameMs, long validUntil) {
        long grace = submittedGameMs > Long.MAX_VALUE - GRACE_MS
            ? Long.MAX_VALUE : submittedGameMs + GRACE_MS;
        long valid = validUntil > Long.MAX_VALUE / 1000L
            ? Long.MAX_VALUE : validUntil * 1000L;
        return Math.min(grace, valid);
    }

    static boolean expired(long gameMs, long confirmationDeadlineMs) {
        return gameMs > confirmationDeadlineMs;
    }

    static boolean positionReached(int initialX, int initialY, int currentX, int currentY,
        int targetX, int targetY) {
        boolean initiallyElsewhere = initialX != targetX || initialY != targetY;
        return initiallyElsewhere && currentX == targetX && currentY == targetY;
    }
}
