package rw.rebuild.agent;

interface MatchProvider {
    String currentMatchId();

    default boolean multiplayerAllowed() {
        return false;
    }
}
