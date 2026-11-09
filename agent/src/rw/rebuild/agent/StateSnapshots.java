package rw.rebuild.agent;

import com.corrodinggames.rts.game.n;
import com.corrodinggames.rts.game.units.am;
import com.corrodinggames.rts.game.units.ao;
import com.corrodinggames.rts.game.units.as;
import com.corrodinggames.rts.game.units.au;
import com.corrodinggames.rts.game.units.av;
import com.corrodinggames.rts.game.units.y;
import com.corrodinggames.rts.gameFramework.l;
import com.corrodinggames.rts.gameFramework.utility.o;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

final class StateSnapshots {
    private StateSnapshots() {
    }

    static String map(l engine, String matchId, long seq) throws Exception {
        Object map = engine.bL;
        Class<?> mapClass = map.getClass();
        int width = mapClass.getField("C").getInt(map);
        int height = mapClass.getField("D").getInt(map);
        float inverseTileW = mapClass.getField("r").getFloat(map);
        float inverseTileH = mapClass.getField("s").getFloat(map);
        Method tileAt = mapClass.getMethod("c", float.class, float.class);
        Map<String, Object> result = base("map", engine, matchId, seq);
        result.put("complete", Boolean.TRUE);
        result.put("width", Integer.valueOf(width));
        result.put("height", Integer.valueOf(height));
        result.put("tile_world_width", Float.valueOf(1.0f / inverseTileW));
        result.put("tile_world_height", Float.valueOf(1.0f / inverseTileH));
        result.put("coordinate_unit", "grid");
        if (engine.dl != null) {
            result.put("path", engine.dl);
        }
        Map<String, Object> legend = new LinkedHashMap<String, Object>();
        legend.put(".", "land");
        legend.put("~", "water");
        legend.put("=", "bridge");
        legend.put("L", "lava");
        legend.put("^", "cliff");
        legend.put("#", "large_cliff");
        legend.put(" ", "void");
        result.put("legend", legend);
        List<Object> resources = new ArrayList<Object>();
        for (Object point : (ArrayList<?>) mapClass.getField("A").get(map)) {
            Class<?> pointClass = point.getClass();
            Map<String, Object> resource = new LinkedHashMap<String, Object>();
            resource.put("x", Integer.valueOf(pointClass.getField("a").getInt(point)));
            resource.put("y", Integer.valueOf(pointClass.getField("b").getInt(point)));
            resources.add(resource);
        }
        result.put("resources", resources);
        List<Object> rows = new ArrayList<Object>(height);
        TileFlags flags = null;
        for (int y = 0; y < height; y++) {
            StringBuilder row = new StringBuilder(width);
            for (int x = 0; x < width; x++) {
                Object tile = tileAt.invoke(map, Float.valueOf((x + 0.5f) / inverseTileW),
                    Float.valueOf((y + 0.5f) / inverseTileH));
                if (tile == null) {
                    row.append(' ');
                    continue;
                }
                if (flags == null) {
                    flags = new TileFlags(tile.getClass());
                }
                row.append(flags.value(tile));
            }
            rows.add(row.toString());
        }
        result.put("rows", rows);
        return Json.write(result);
    }

    static String snapshot(l engine, String matchId, long seq, Set<Long> delegated) {
        n team = engine.bs;
        Map<String, Object> result = base("snapshot", engine, matchId, seq);
        Map<String, Object> teamData = new LinkedHashMap<String, Object>();
        teamData.put("id", Integer.valueOf(team.k));
        teamData.put("funds", Double.valueOf(team.o));
        result.put("team", teamData);
        Map<String, Object> map = new LinkedHashMap<String, Object>();
        map.put("width", Integer.valueOf(engine.bL.C));
        map.put("height", Integer.valueOf(engine.bL.D));
        result.put("map", map);
        List<Object> delegatedIds = new ArrayList<Object>();
        for (Long id : new TreeSet<Long>(delegated)) {
            delegatedIds.add(id);
        }
        result.put("delegated_unit_ids", delegatedIds);
        List<Object> own = new ArrayList<Object>();
        List<Object> allies = new ArrayList<Object>();
        List<Object> enemies = new ArrayList<Object>();
        o units = am.bF();
        Object[] array = units.b();
        int size = units.size();
        for (int i = 0; i < size; i++) {
            Object candidate = array[i];
            if (!(candidate instanceof am)) {
                continue;
            }
            am unit = (am) candidate;
            if (unit.bV || unit.ej || unit.bX == null) {
                continue;
            }
            try {
                if (unit.bX == team) {
                    own.add(unit(engine, unit, delegated.contains(Long.valueOf(unit.eh)), true));
                } else if (team.d(unit.bX)) {
                    allies.add(unit(engine, unit, false, false));
                } else if (team.c(unit.bX) && unit.d(team)) {
                    enemies.add(unit(engine, unit, false, false));
                }
            } catch (Throwable failure) {
                Log.error("unit observation failed for id=" + unit.eh, failure);
            }
        }
        result.put("own", own);
        result.put("allies", allies);
        result.put("visible_enemies", enemies);
        return Json.write(result);
    }

    private static Map<String, Object> unit(l engine, am unit, boolean delegated, boolean own)
        throws Exception {
        Map<String, Object> result = new LinkedHashMap<String, Object>();
        as type = unit.r();
        result.put("id", Long.valueOf(unit.eh));
        result.put("type", type.i());
        result.put("domain", domain(type));
        result.put("movement", movement(type));
        result.put("x", Integer.valueOf(gridX(engine, unit.eo)));
        result.put("y", Integer.valueOf(gridY(engine, unit.ep)));
        result.put("team", Integer.valueOf(unit.bX.k));
        result.put("hp", Float.valueOf(unit.cu));
        result.put("max_hp", Float.valueOf(unit.cv));
        result.put("building", Boolean.valueOf(type.j()));
        result.put("footprint", footprint(unit));
        if (unit.cm < 1.0f) {
            result.put("construction_progress", Float.valueOf(unit.cm));
        }
        if (own) {
            result.put("delegated", Boolean.valueOf(delegated));
            result.put("can_build", Boolean.valueOf(type.l()));
        }
        if (own) {
            result.put("actions", GameReflect.actionIds(unit));
            result.put("action_details", GameReflect.actionDetails(unit));
        }
        if (unit instanceof y) {
            au waypoint = ((y) unit).ar();
            if (waypoint != null) {
                Map<String, Object> order = new LinkedHashMap<String, Object>();
                order.put("kind", waypointKind(waypoint.d()));
                order.put("x", Integer.valueOf(gridX(engine, waypoint.g())));
                order.put("y", Integer.valueOf(gridY(engine, waypoint.h())));
                if (waypoint.a() != null) {
                    order.put("build_type", waypoint.a().i());
                }
                result.put("current_order", order);
            }
        }
        if (own) {
            com.corrodinggames.rts.gameFramework.utility.m queue = GameReflect.queue(unit);
            if (queue != null) {
                List<Object> items = new ArrayList<Object>();
                for (Object item : queue) {
                    Map<String, Object> queued = new LinkedHashMap<String, Object>();
                    queued.put("action", GameReflect.queueItemAction(item));
                    queued.put("count", Integer.valueOf(GameReflect.queueItemCount(item)));
                    queued.put("progress", Float.valueOf(GameReflect.queueItemProgress(item)));
                    as queuedType = GameReflect.queueItemType(item);
                    if (queuedType != null) {
                        queued.put("unit_type", queuedType.i());
                    }
                    items.add(queued);
                }
                result.put("production_queue", items);
            }
        }
        return result;
    }

    private static Object footprint(am unit) {
        try {
            android.graphics.Rect rect = unit.cd();
            if (rect == null) {
                return "unknown";
            }
            return FootprintPolicy.of(rect.a, rect.b, rect.c, rect.d);
        } catch (Throwable ignored) {
            return "unknown";
        }
    }

    private static String domain(as type) {
        try {
            if (type.j() || type.l()) {
                return "build";
            }
            ao movement = type.o();
            if (movement == ao.d) {
                return "air";
            }
            if (movement == ao.e) {
                return "navy";
            }
            if (movement == ao.b || movement == ao.f || movement == ao.g || movement == ao.h) {
                return "land";
            }
        } catch (Throwable ignored) {
        }
        return "unknown";
    }

    private static String movement(as type) {
        try {
            ao movement = type.o();
            return movement == null ? "unknown" : movement.name();
        } catch (Throwable ignored) {
            return "unknown";
        }
    }

    private static String waypointKind(av kind) {
        if (kind == av.a) {
            return "move";
        }
        if (kind == av.c) {
            return "build";
        }
        if (kind == av.h) {
            return "attack_move";
        }
        return kind.name();
    }

    private static Map<String, Object> base(String type, l engine, String matchId, long seq) {
        Map<String, Object> result = new LinkedHashMap<String, Object>();
        result.put("type", type);
        result.put("match_id", matchId);
        result.put("seq", Long.valueOf(seq));
        result.put("game_s", Long.valueOf(GameRuntime.gameSeconds(engine)));
        result.put("game_ms", Integer.valueOf(engine.by));
        result.put("tick", Integer.valueOf(engine.bx));
        return result;
    }

    static int gridX(l engine, float worldX) {
        return (int) Math.floor(worldX * engine.bL.r);
    }

    static int gridY(l engine, float worldY) {
        return (int) Math.floor(worldY * engine.bL.s);
    }

    static float worldX(l engine, int gridX) {
        return (gridX + 0.5f) / engine.bL.r;
    }

    static float worldY(l engine, int gridY) {
        return (gridY + 0.5f) / engine.bL.s;
    }

    private static final class TileFlags {
        private final Field largeCliff;
        private final Field lava;
        private final Field cliff;
        private final Field bridge;
        private final Field water;

        TileFlags(Class<?> tileClass) throws Exception {
            largeCliff = tileClass.getField("k");
            lava = tileClass.getField("g");
            cliff = tileClass.getField("h");
            bridge = tileClass.getField("f");
            water = tileClass.getField("e");
        }

        char value(Object tile) throws Exception {
            if (largeCliff.getBoolean(tile)) {
                return '#';
            }
            if (lava.getBoolean(tile)) {
                return 'L';
            }
            if (cliff.getBoolean(tile)) {
                return '^';
            }
            if (bridge.getBoolean(tile)) {
                return '=';
            }
            if (water.getBoolean(tile)) {
                return '~';
            }
            return '.';
        }
    }
}
