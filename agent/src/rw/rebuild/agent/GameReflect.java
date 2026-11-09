package rw.rebuild.agent;

import com.corrodinggames.rts.game.units.am;
import com.corrodinggames.rts.game.units.as;
import com.corrodinggames.rts.game.units.y;
import com.corrodinggames.rts.gameFramework.utility.m;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

final class GameReflect {
    private static Class<?> actionClass;
    private static Class<?> factoryClass;
    private static Class<?> queueItemClass;
    private static Method actionId;
    private static Method actionAvailable;
    private static Method actionType;
    private static Method actionProducesUnit;
    private static Method actionKey;
    private static Method actionKeyValue;
    private static Method factoryQueue;
    private static Field itemAction;
    private static Field itemCount;
    private static Field itemProgress;
    private static Field itemType;
    private static final Map<String, Map<String, Object>> footprintCache =
        new LinkedHashMap<String, Map<String, Object>>();

    private GameReflect() {
    }

    private static synchronized void initialize() throws Exception {
        if (actionClass != null) {
            return;
        }
        actionClass = Class.forName("com.corrodinggames.rts.game.units.a.s");
        factoryClass = Class.forName("com.corrodinggames.rts.game.units.d.l");
        queueItemClass = Class.forName("com.corrodinggames.rts.game.units.d.j");
        Class<?> actionIdClass = Class.forName("com.corrodinggames.rts.game.units.a.c");
        actionId = actionClass.getMethod("O");
        actionAvailable = actionClass.getMethod("b", am.class);
        actionType = actionClass.getMethod("i");
        actionProducesUnit = actionClass.getMethod("g");
        actionKey = actionClass.getMethod("N");
        actionKeyValue = actionIdClass.getMethod("a");
        factoryQueue = factoryClass.getMethod("dx");
        itemAction = queueItemClass.getField("j");
        itemCount = queueItemClass.getField("a");
        itemProgress = queueItemClass.getField("m");
        itemType = queueItemClass.getField("g");
    }

    static Object action(y unit, String id) throws Exception {
        initialize();
        for (Object candidate : unit.N()) {
            if (actionClass.isInstance(candidate) && id.equals(actionId.invoke(candidate))) {
                return candidate;
            }
        }
        throw new IllegalArgumentException("unit does not have exact action id: " + id);
    }

    static List<String> actionIds(am unit) throws Exception {
        initialize();
        List<String> result = new ArrayList<String>();
        for (Object candidate : unit.N()) {
            if (actionClass.isInstance(candidate)) {
                String id = (String) actionId.invoke(candidate);
                if (id != null && !id.startsWith("<")) {
                    result.add(id);
                }
            }
        }
        return result;
    }

    static List<Map<String, Object>> actionDetails(am unit) throws Exception {
        initialize();
        List<Map<String, Object>> result = new ArrayList<Map<String, Object>>();
        for (Object candidate : unit.N()) {
            if (!actionClass.isInstance(candidate)) {
                continue;
            }
            String id = (String) actionId.invoke(candidate);
            as target = type(candidate);
            if (id == null || id.startsWith("<") || target == null) {
                continue;
            }
            Map<String, Object> detail = new LinkedHashMap<String, Object>();
            detail.put("id", id);
            detail.put("target_type", target.i());
            detail.put("building", Boolean.valueOf(target.j()));
            detail.put("produces_unit", Boolean.valueOf(producesUnit(candidate)));
            detail.put("available", Boolean.valueOf(available(candidate, unit)));
            if (target.j()) {
                try {
                    detail.put("footprint", footprint(target));
                } catch (Exception failure) {
                    detail.put("footprint", "unknown");
                }
            }
            result.add(detail);
        }
        return result;
    }

    @SuppressWarnings("unchecked")
    static synchronized Map<String, Object> footprint(as type) throws Exception {
        String id = type.i();
        Map<String, Object> cached = footprintCache.get(id);
        if (cached != null) {
            return cached;
        }
        Object value;
        if (type instanceof com.corrodinggames.rts.game.units.custom.l) {
            android.graphics.Rect rect = ((com.corrodinggames.rts.game.units.custom.l) type).cY;
            if (rect == null) {
                throw new IllegalArgumentException("building footprint is unknown: " + id);
            }
            value = FootprintPolicy.of(rect.a, rect.b, rect.c, rect.d);
        } else {
            int[] known = knownBuiltinFootprint(id);
            if (known == null) {
                throw new IllegalArgumentException("building footprint definition is unavailable: " + id);
            }
            value = FootprintPolicy.of(known[2], known[3],
                known[2] + known[0] - 1, known[3] + known[1] - 1);
        }
        if (!(value instanceof Map)) {
            throw new IllegalArgumentException("building footprint is unknown: " + id);
        }
        cached = (Map<String, Object>) value;
        footprintCache.put(id, cached);
        return cached;
    }

    private static int[] knownBuiltinFootprint(String id) {
        if ("landFactory".equals(id)) {
            return new int[]{3, 5, -1, -1};
        }
        if ("airFactory".equals(id)) {
            return new int[]{3, 4, -1, -1};
        }
        if ("seaFactory".equals(id)) {
            return new int[]{5, 6, -2, -1};
        }
        if ("fabricatorT1".equals(id)) {
            return new int[]{3, 3, -1, -1};
        }
        if ("commandCenter".equals(id)) {
            return new int[]{3, 4, -1, -1};
        }
        if ("extractorT1".equals(id) || "extractorT2".equals(id)) {
            return new int[]{1, 1, 0, 0};
        }
        if ("mechFactory".equals(id) || "mechFactoryT2".equals(id)) {
            return new int[]{3, 5, -1, -1};
        }
        if ("outpostT1".equals(id)) {
            return new int[]{3, 3, -1, -1};
        }
        return null;
    }

    static boolean available(Object action, am unit) throws Exception {
        initialize();
        return ((Boolean) actionAvailable.invoke(action, unit)).booleanValue();
    }

    static as type(Object action) throws Exception {
        initialize();
        return (as) actionType.invoke(action);
    }

    static boolean producesUnit(Object action) throws Exception {
        initialize();
        return ((Boolean) actionProducesUnit.invoke(action)).booleanValue();
    }

    static Object key(Object action) throws Exception {
        initialize();
        return actionKey.invoke(action);
    }

    static m queue(am unit) throws Exception {
        initialize();
        if (!factoryClass.isInstance(unit)) {
            return null;
        }
        return (m) factoryQueue.invoke(unit);
    }

    static boolean queueItemMatches(Object item, Object key) throws Exception {
        initialize();
        Object actual = itemAction.get(item);
        return actual != null && actual.equals(key);
    }

    static String queueItemAction(Object item) throws Exception {
        initialize();
        return (String) actionKeyValue.invoke(itemAction.get(item));
    }

    static int queueItemCount(Object item) throws Exception {
        initialize();
        return itemCount.getInt(item);
    }

    static float queueItemProgress(Object item) throws Exception {
        initialize();
        return itemProgress.getFloat(item);
    }

    static as queueItemType(Object item) throws Exception {
        initialize();
        return (as) itemType.get(item);
    }
}
