package rw.rebuild.agent;

import java.util.LinkedHashMap;
import java.util.Map;

final class FootprintPolicy {
    private FootprintPolicy() {
    }

    static Object of(int left, int top, int right, int bottom) {
        int width = right - left + 1;
        int height = bottom - top + 1;
        if (width <= 0 || height <= 0) {
            return "unknown";
        }
        Map<String, Object> result = new LinkedHashMap<String, Object>();
        result.put("w", Integer.valueOf(width));
        result.put("h", Integer.valueOf(height));
        result.put("ox", Integer.valueOf(left));
        result.put("oy", Integer.valueOf(top));
        return result;
    }

    static boolean matches(Object value, Map<String, Object> actual) {
        if (!(value instanceof java.util.List) || ((java.util.List<?>) value).size() != 2) {
            return false;
        }
        java.util.List<?> requested = (java.util.List<?>) value;
        if (!(requested.get(0) instanceof Number) || !(requested.get(1) instanceof Number)) {
            return false;
        }
        return ((Number) requested.get(0)).intValue() == ((Number) actual.get("w")).intValue()
            && ((Number) requested.get(1)).intValue() == ((Number) actual.get("h")).intValue();
    }
}
