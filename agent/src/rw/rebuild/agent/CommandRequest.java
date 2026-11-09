package rw.rebuild.agent;

import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;

final class CommandRequest {
    private static final Set<String> ACTORS = Collections.unmodifiableSet(new HashSet<String>(
        Arrays.asList("commander", "land", "build", "air", "navy", "fast")));

    final String requestId;
    final String taskId;
    final String actor;
    final String verb;
    final long createdGameS;
    final long validUntil;
    final long baseSeq;
    final String matchId;
    final Map<String, Object> payload;

    private CommandRequest(String requestId, String taskId, String actor, String verb,
        long createdGameS, long validUntil, long baseSeq, String matchId,
        Map<String, Object> payload) {
        this.requestId = requestId;
        this.taskId = taskId;
        this.actor = actor;
        this.verb = verb;
        this.createdGameS = createdGameS;
        this.validUntil = validUntil;
        this.baseSeq = baseSeq;
        this.matchId = matchId;
        this.payload = payload;
    }

    static CommandRequest parse(String line) {
        Object parsed = Json.parse(line);
        Map<String, Object> root = object(parsed, "command");
        Object type = root.get("type");
        if (type != null && !"command".equals(type)) {
            throw new IllegalArgumentException("type must be command");
        }
        String requestId = string(root, "request_id", true);
        String taskId = string(root, "task_id", true);
        String actor = string(root, "actor", true);
        if (!ACTORS.contains(actor)) {
            throw new IllegalArgumentException("actor is not an authorized model role");
        }
        String verb = string(root, "verb", true);
        long createdGameS = integer(root, "created_game_s");
        long validUntil = integer(root, "valid_until");
        long baseSeq = integer(root, "base_seq");
        if (createdGameS < 0 || validUntil < createdGameS || baseSeq < 0) {
            throw new IllegalArgumentException("invalid validity window or base_seq");
        }
        String matchId = root.containsKey("match_id") ? string(root, "match_id", true) : null;
        Map<String, Object> payload = root.containsKey("payload")
            ? object(root.get("payload"), "payload") : new LinkedHashMap<String, Object>();
        return new CommandRequest(requestId, taskId, actor, verb, createdGameS,
            validUntil, baseSeq, matchId, payload);
    }

    static String string(Map<String, Object> map, String key, boolean required) {
        Object value = map.get(key);
        if (!(value instanceof String) || ((String) value).isEmpty()) {
            if (required) {
                throw new IllegalArgumentException(key + " must be a non-empty string");
            }
            return null;
        }
        return (String) value;
    }

    static long integer(Map<String, Object> map, String key) {
        Object value = map.get(key);
        if (!(value instanceof Long)) {
            throw new IllegalArgumentException(key + " must be an integer");
        }
        return ((Long) value).longValue();
    }

    @SuppressWarnings("unchecked")
    static Map<String, Object> object(Object value, String name) {
        if (!(value instanceof Map)) {
            throw new IllegalArgumentException(name + " must be an object");
        }
        return (Map<String, Object>) value;
    }
}
