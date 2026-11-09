package rw.rebuild.agent;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

final class BuildPayload {
    final List<Long> builderIds;
    final int gridX;
    final int gridY;

    private BuildPayload(List<Long> builderIds, int gridX, int gridY) {
        this.builderIds = builderIds;
        this.gridX = gridX;
        this.gridY = gridY;
    }

    static BuildPayload parse(Map<String, Object> payload, int mapWidth, int mapHeight) {
        boolean singleBuilder = payload.containsKey("builder");
        boolean builderArray = payload.containsKey("builders");
        if (singleBuilder == builderArray) {
            throw new IllegalArgumentException("use exactly one of builder or builders");
        }
        boolean arrayTarget = payload.containsKey("target");
        boolean legacyX = payload.containsKey("x");
        boolean legacyY = payload.containsKey("y");
        if (arrayTarget && (legacyX || legacyY)) {
            throw new IllegalArgumentException("target cannot be combined with x/y");
        }
        List<Long> ids;
        int[] grid;
        if (builderArray) {
            if (!arrayTarget || legacyX || legacyY) {
                throw new IllegalArgumentException("builders requires target and forbids x/y");
            }
            ids = ids(payload, "builders");
            grid = point(payload.get("target"), "target");
        } else {
            if (arrayTarget) {
                throw new IllegalArgumentException("builder requires x/y and forbids target");
            }
            long builderId = CommandRequest.integer(payload, "builder");
            long x = CommandRequest.integer(payload, "x");
            long y = CommandRequest.integer(payload, "y");
            if (builderId <= 0) {
                throw new IllegalArgumentException("builder must be a positive integer");
            }
            if (x > Integer.MAX_VALUE || y > Integer.MAX_VALUE
                || x < Integer.MIN_VALUE || y < Integer.MIN_VALUE) {
                throw new IllegalArgumentException("target grid coordinate is out of range");
            }
            ids = new ArrayList<Long>();
            ids.add(Long.valueOf(builderId));
            grid = new int[]{(int) x, (int) y};
        }
        if (ids.isEmpty()) {
            throw new IllegalArgumentException("builders must be non-empty");
        }
        checkGrid(grid, mapWidth, mapHeight, "target");
        if (payload.containsKey("footprint_cells")) {
            footprint(payload.get("footprint_cells"), mapWidth, mapHeight);
        }
        return new BuildPayload(ids, grid[0], grid[1]);
    }

    private static List<Long> ids(Map<String, Object> payload, String key) {
        Object value = payload.get(key);
        if (!(value instanceof List) || ((List<?>) value).isEmpty()) {
            throw new IllegalArgumentException(key + " must be a non-empty integer array");
        }
        List<Long> result = new ArrayList<Long>();
        Set<Long> unique = new HashSet<Long>();
        for (Object item : (List<?>) value) {
            if (!(item instanceof Long) || ((Long) item).longValue() <= 0) {
                throw new IllegalArgumentException(key + " must contain positive integers");
            }
            Long id = (Long) item;
            if (!unique.add(id)) {
                throw new IllegalArgumentException(key + " contains a duplicate unit id");
            }
            result.add(id);
        }
        if (result.size() > 256) {
            throw new IllegalArgumentException(key + " exceeds 256 units");
        }
        return result;
    }

    private static void footprint(Object value, int mapWidth, int mapHeight) {
        if (!(value instanceof List) || ((List<?>) value).isEmpty()) {
            throw new IllegalArgumentException("footprint_cells must be a non-empty array");
        }
        Set<String> unique = new HashSet<String>();
        for (Object cell : (List<?>) value) {
            int[] point = point(cell, "footprint_cells");
            checkGrid(point, mapWidth, mapHeight, "footprint_cells");
            if (!unique.add(point[0] + "," + point[1])) {
                throw new IllegalArgumentException("footprint_cells contains a duplicate cell");
            }
        }
    }

    private static int[] point(Object value, String name) {
        if (!(value instanceof List) || ((List<?>) value).size() != 2) {
            throw new IllegalArgumentException(name + " must be an [x, y] integer array");
        }
        List<?> point = (List<?>) value;
        if (!(point.get(0) instanceof Long) || !(point.get(1) instanceof Long)) {
            throw new IllegalArgumentException(name + " must contain integer grid coordinates");
        }
        long x = ((Long) point.get(0)).longValue();
        long y = ((Long) point.get(1)).longValue();
        if (x > Integer.MAX_VALUE || y > Integer.MAX_VALUE
            || x < Integer.MIN_VALUE || y < Integer.MIN_VALUE) {
            throw new IllegalArgumentException(name + " grid coordinate is out of range");
        }
        return new int[]{(int) x, (int) y};
    }

    private static void checkGrid(int[] point, int mapWidth, int mapHeight, String name) {
        if (point[0] < 0 || point[1] < 0 || point[0] >= mapWidth || point[1] >= mapHeight) {
            throw new IllegalArgumentException(name + " grid is outside the map");
        }
    }
}
