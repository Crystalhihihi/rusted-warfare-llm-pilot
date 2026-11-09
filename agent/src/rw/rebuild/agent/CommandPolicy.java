package rw.rebuild.agent;

final class CommandPolicy {
    private CommandPolicy() {
    }

    static boolean baseSeqAllowed(String actor, long baseSeq, long currentSeq) {
        if (baseSeq < 0 || currentSeq < 0 || baseSeq > currentSeq) {
            return false;
        }
        return !"fast".equals(actor) || baseSeq == currentSeq;
    }

    static boolean multiplayerCommandAllowed(boolean allowMultiplayer, boolean networkGame) {
        return !networkGame || allowMultiplayer;
    }

    static boolean verbAllowedForActor(String actor, String verb) {
        return !"fast".equals(actor) || "move".equals(verb);
    }
}
