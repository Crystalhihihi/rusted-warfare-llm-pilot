package rw.rebuild.agent;

import com.corrodinggames.rts.game.units.am;
import com.corrodinggames.rts.game.units.as;
import com.corrodinggames.rts.game.units.au;
import com.corrodinggames.rts.game.units.av;
import com.corrodinggames.rts.game.units.y;
import com.corrodinggames.rts.gameFramework.e;
import com.corrodinggames.rts.gameFramework.l;
import com.corrodinggames.rts.gameFramework.w;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

final class GameCommands {
    private static final class Pending {
        final CommandRequest request;
        final List<Long> unitIds;
        final int submittedTick;
        final long submittedGameMs;
        final long confirmationDeadlineMs;
        final Map<Long, float[]> initialPositions;
        final Set<Long> confirmedIds = new LinkedHashSet<Long>();
        final Set<Long> waypointIds = new LinkedHashSet<Long>();
        final Set<Long> positionIds = new LinkedHashSet<Long>();
        final Set<Long> constructionIds = new LinkedHashSet<Long>();
        final float worldX;
        final float worldY;
        final as buildType;
        final Set<Long> buildingsBefore;
        final String actionId;
        final int actionCountBefore;

        Pending(CommandRequest request, List<Long> unitIds, int submittedTick, long submittedGameMs,
            Map<Long, float[]> initialPositions, float worldX, float worldY, as buildType,
            Set<Long> buildingsBefore, String actionId, int actionCountBefore) {
            this.request = request;
            this.unitIds = unitIds;
            this.submittedTick = submittedTick;
            this.submittedGameMs = submittedGameMs;
            this.confirmationDeadlineMs = ConfirmationPolicy.deadline(submittedGameMs, request.validUntil);
            this.initialPositions = initialPositions;
            this.worldX = worldX;
            this.worldY = worldY;
            this.buildType = buildType;
            this.buildingsBefore = buildingsBefore;
            this.actionId = actionId;
            this.actionCountBefore = actionCountBefore;
        }
    }

    private final GameRuntime runtime;
    private final Set<String> requestIds = new HashSet<String>();
    private final Set<Long> delegated = new LinkedHashSet<Long>();
    private final List<Pending> pending = new ArrayList<Pending>();
    private Method setAction;

    GameCommands(GameRuntime runtime) {
        this.runtime = runtime;
    }

    Set<Long> delegatedIds() {
        return delegated;
    }

    void reset(l engine, String reason) {
        for (Pending item : pending) {
            Map<String, Object> detail = pendingDetail(item);
            detail.put("final_outcome", "unknown");
            runtime.receipt(item.request, engine, "failed", item.confirmedIds.size(), reason, detail);
        }
        pending.clear();
        requestIds.clear();
        delegated.clear();
    }

    void handle(l engine, NdjsonServer.InboundLine line) {
        CommandRequest request;
        try {
            request = CommandRequest.parse(line.text);
        } catch (Throwable failure) {
            runtime.malformed(engine, "invalid_command_envelope", line.matchId);
            return;
        }
        if (line.matchId == null || !line.matchId.equals(runtime.currentMatchId())
            || (request.matchId != null && !request.matchId.equals(runtime.currentMatchId()))) {
            String receiptMatch = request.matchId == null ? line.matchId : request.matchId;
            runtime.receipt(request, engine, "failed", 0,
                line.matchId == null ? "no_active_match_at_read" : "match_changed", null, receiptMatch);
            return;
        }
        if (!requestIds.add(request.requestId)) {
            Map<String, Object> detail = new LinkedHashMap<String, Object>();
            detail.put("duplicate", Boolean.TRUE);
            detail.put("executed_again", Boolean.FALSE);
            fail(request, engine, "duplicate_request_id", detail);
            return;
        }
        runtime.receipt(request, engine, "received", 0, null, null);
        long gameS = GameRuntime.gameSeconds(engine);
        if (gameS < request.createdGameS) {
            fail(request, engine, "command_not_yet_valid", null);
            return;
        }
        if (gameS > request.validUntil) {
            fail(request, engine, "expired", null);
            return;
        }
        if (!CommandPolicy.baseSeqAllowed(request.actor, request.baseSeq, runtime.currentSeq())) {
            fail(request, engine, request.baseSeq > runtime.currentSeq()
                ? "future_base_seq" : "stale_base_seq", null);
            return;
        }
        if (!CommandPolicy.verbAllowedForActor(request.actor, request.verb)) {
            fail(request, engine, "unsupported_verb_fast", null);
            return;
        }
        if (!CommandPolicy.multiplayerCommandAllowed(runtime.multiplayerAllowed(), engine.bX.B)) {
            fail(request, engine, "multiplayer_disabled", null);
            return;
        }
        if ("delegate".equals(request.verb)) {
            delegate(request, engine);
            return;
        }
        if ("buildq".equals(request.verb)) {
            fail(request, engine, "unsupported_verb_buildq", null);
            return;
        }
        if (!"move".equals(request.verb) && !"build".equals(request.verb)
            && !"train".equals(request.verb) && !"upgrade".equals(request.verb)) {
            fail(request, engine, "unsupported_verb", null);
            return;
        }
        try {
            if ("move".equals(request.verb)) {
                move(request, engine);
            } else if ("build".equals(request.verb)) {
                build(request, engine);
            } else if ("train".equals(request.verb)) {
                train(request, engine);
            } else {
                upgrade(request, engine);
            }
        } catch (IllegalArgumentException failure) {
            Map<String, Object> detail = new LinkedHashMap<String, Object>();
            detail.put("reason", failure.getMessage());
            fail(request, engine, "invalid_payload", detail);
        } catch (Throwable failure) {
            Log.error("command handling failed for request=" + request.requestId, failure);
            Map<String, Object> detail = new LinkedHashMap<String, Object>();
            detail.put("final_outcome", "unknown");
            fail(request, engine, "command_exception", detail);
        }
    }

    private void delegate(CommandRequest request, l engine) {
        try {
            List<Long> ids = ids(request.payload, "unit_ids");
            Set<Long> requested = new LinkedHashSet<Long>();
            for (Long id : ids) {
                y unit = ownOrderable(engine, id.longValue(), false);
                requested.add(Long.valueOf(unit.eh));
            }
            delegated.addAll(requested);
            Map<String, Object> detail = new LinkedHashMap<String, Object>();
            detail.put("delegated_unit_ids", new ArrayList<Long>(requested));
            detail.put("all_delegated_unit_ids", new ArrayList<Long>(delegated));
            runtime.receipt(request, engine, "accepted", requested.size(), null, detail);
        } catch (IllegalArgumentException failure) {
            Map<String, Object> detail = new LinkedHashMap<String, Object>();
            detail.put("reason", failure.getMessage());
            fail(request, engine, "invalid_delegation", detail);
        }
    }

    private void move(CommandRequest request, l engine) {
        List<Long> ids = ids(request.payload, "unit_ids");
        int[] grid = grid(request, engine);
        List<y> units = new ArrayList<y>();
        for (Long id : ids) {
            units.add(ownOrderable(engine, id.longValue(), true));
        }
        float worldX = StateSnapshots.worldX(engine, grid[0]);
        float worldY = StateSnapshots.worldY(engine, grid[1]);
        try {
            e command = engine.cf.b(engine.bs);
            for (y unit : units) {
                command.a(unit);
            }
            command.a(worldX, worldY);
            pending.add(new Pending(request, ids, engine.bx, engine.by, positions(units), worldX, worldY,
                null, null, null, 0));
        } catch (Throwable failure) {
            submissionFailed(request, engine, failure);
        }
    }

    private void build(CommandRequest request, l engine) throws Exception {
        BuildPayload input = BuildPayload.parse(request.payload, engine.bL.C, engine.bL.D);
        String actionId = CommandRequest.string(request.payload, "action", true);
        List<y> builders = new ArrayList<y>();
        as buildType = null;
        for (Long id : input.builderIds) {
            y builder = ownOrderable(engine, id.longValue(), true);
            if (!builder.r().l()) {
                throw new IllegalArgumentException("builder is not a construction unit: " + id);
            }
            Object action = GameReflect.action(builder, actionId);
            if (!GameReflect.available(action, builder)) {
                throw new IllegalArgumentException("action is not currently available for builder: " + id);
            }
            as actionType = GameReflect.type(action);
            if (actionType == null || !actionType.j()) {
                throw new IllegalArgumentException("action does not create a building");
            }
            if (buildType == null) {
                buildType = actionType;
            } else if (buildType != actionType) {
                throw new IllegalArgumentException("builders do not share the same building action");
            }
            builders.add(builder);
        }
        String buildingId = CommandRequest.string(request.payload, "building", true);
        Map<String, Object> footprint = GameReflect.footprint(buildType);
        if (!buildingId.equals(buildType.i()) || !FootprintPolicy.matches(request.payload.get("footprint"), footprint)) {
            throw new IllegalArgumentException("building type or footprint does not match the real action");
        }
        int centerX = input.gridX - ((Number) footprint.get("ox")).intValue();
        int centerY = input.gridY - ((Number) footprint.get("oy")).intValue();
        float worldX = StateSnapshots.worldX(engine, centerX);
        float worldY = StateSnapshots.worldY(engine, centerY);
        Set<Long> before = buildingsAt(engine, centerX, centerY);
        try {
            e command = engine.cf.b(engine.bs);
            for (y builder : builders) {
                command.a(builder);
            }
            command.a(worldX, worldY, buildType, 1);
            pending.add(new Pending(request, input.builderIds, engine.bx, engine.by, positions(builders),
                worldX, worldY, buildType, before, actionId, 0));
        } catch (Throwable failure) {
            submissionFailed(request, engine, failure);
        }
    }

    private void train(CommandRequest request, l engine) throws Exception {
        long factoryId = CommandRequest.integer(request.payload, "factory");
        String actionId = CommandRequest.string(request.payload, "action", true);
        y factory = ownOrderable(engine, factoryId, true);
        if (factory.cm < 1.0f) {
            throw new IllegalArgumentException("factory construction is incomplete");
        }
        if (GameReflect.queue(factory) == null) {
            throw new IllegalArgumentException("factory production queue is not observable");
        }
        Object action = GameReflect.action(factory, actionId);
        if (!GameReflect.available(action, factory)) {
            throw new IllegalArgumentException("action is not currently available");
        }
        if (GameReflect.type(action) == null || !GameReflect.producesUnit(action)) {
            throw new IllegalArgumentException("action is not unit production");
        }
        int before = actionCount(factory, action);
        try {
            e command = engine.cf.b(engine.bs);
            command.a(factory);
            setAction(command, action);
            List<Long> ids = new ArrayList<Long>();
            ids.add(Long.valueOf(factory.eh));
            pending.add(new Pending(request, ids, engine.bx, engine.by,
                positions(java.util.Collections.singletonList(factory)), 0, 0, null, null, actionId, before));
        } catch (Throwable failure) {
            submissionFailed(request, engine, failure);
        }
    }

    private void upgrade(CommandRequest request, l engine) throws Exception {
        long targetId = CommandRequest.integer(request.payload, "target_unit_id");
        String actionId = CommandRequest.string(request.payload, "action", true);
        String buildingId = CommandRequest.string(request.payload, "building", true);
        int[] grid = grid(request, engine);
        y target = ownOrderable(engine, targetId, true);
        if (!target.r().j()) {
            throw new IllegalArgumentException("upgrade target is not a building");
        }
        if (target.cm < 1.0f) {
            throw new IllegalArgumentException("upgrade target construction is incomplete");
        }
        if (StateSnapshots.gridX(engine, target.eo) != grid[0]
            || StateSnapshots.gridY(engine, target.ep) != grid[1]) {
            throw new IllegalArgumentException("upgrade target is not at the explicit grid");
        }
        Object action = GameReflect.action(target, actionId);
        if (!GameReflect.available(action, target)) {
            throw new IllegalArgumentException("upgrade action is not currently available for target");
        }
        as upgradeType = GameReflect.type(action);
        if (upgradeType == null || !upgradeType.j() || !buildingId.equals(upgradeType.i())) {
            throw new IllegalArgumentException("action does not upgrade to the explicit building type");
        }
        if (GameReflect.queue(target) == null) {
            throw new IllegalArgumentException("upgrade action queue is not observable");
        }
        int before = actionCount(target, action);
        try {
            e command = engine.cf.b(engine.bs);
            command.a(target);
            setAction(command, action);
            List<Long> ids = new ArrayList<Long>();
            ids.add(Long.valueOf(target.eh));
            pending.add(new Pending(request, ids, engine.bx, engine.by,
                positions(java.util.Collections.singletonList(target)), 0, 0, null, null, actionId, before));
        } catch (Throwable failure) {
            submissionFailed(request, engine, failure);
        }
    }

    void observe(l engine) {
        Iterator<Pending> iterator = pending.iterator();
        while (iterator.hasNext()) {
            Pending item = iterator.next();
            if (engine.bx <= item.submittedTick) {
                continue;
            }
            if (ConfirmationPolicy.expired(engine.by, item.confirmationDeadlineMs)
                && item.confirmedIds.isEmpty()) {
                failPending(item, engine, pendingDetail(item));
                iterator.remove();
                continue;
            }
            boolean finished;
            if ("train".equals(item.request.verb)) {
                finished = observeTrain(engine, item);
            } else if ("upgrade".equals(item.request.verb)) {
                finished = observeUpgrade(engine, item);
            } else {
                finished = observeWaypoints(engine, item);
            }
            if (finished) {
                iterator.remove();
            }
        }
    }

    private boolean observeTrain(l engine, Pending item) {
        Map<String, Object> detail = pendingDetail(item);
        try {
            y factory = ownOrderable(engine, item.unitIds.get(0).longValue(), true);
            Object action = action(factory, item.actionId);
            int after = actionCount(factory, action);
            detail.put("queue_count_before", Integer.valueOf(item.actionCountBefore));
            detail.put("queue_count_after", Integer.valueOf(after));
            if (after > item.actionCountBefore) {
                item.confirmedIds.add(Long.valueOf(factory.eh));
                detail.put("evidence", "production_queue");
                detail.put("accepted_unit_ids", item.unitIds);
                detail.put("unconfirmed_unit_ids", new ArrayList<Long>());
                runtime.receipt(item.request, engine, "accepted", 1, null, detail);
                return true;
            }
        } catch (Throwable failure) {
            detail.put("reason", failure.getMessage());
            return failPending(item, engine, detail);
        }
        if (ConfirmationPolicy.expired(engine.by, item.confirmationDeadlineMs)) {
            return failPending(item, engine, detail);
        }
        return false;
    }

    private boolean observeUpgrade(l engine, Pending item) {
        Map<String, Object> detail = pendingDetail(item);
        try {
            y target = ownOrderable(engine, item.unitIds.get(0).longValue(), true);
            Object action = action(target, item.actionId);
            int after = actionCount(target, action);
            detail.put("queue_count_before", Integer.valueOf(item.actionCountBefore));
            detail.put("queue_count_after", Integer.valueOf(after));
            if (after > item.actionCountBefore) {
                item.confirmedIds.add(Long.valueOf(target.eh));
                detail.put("evidence", "upgrade_queue");
                detail.put("accepted_unit_ids", item.unitIds);
                detail.put("unconfirmed_unit_ids", new ArrayList<Long>());
                runtime.receipt(item.request, engine, "accepted", 1, null, detail);
                return true;
            }
        } catch (Throwable failure) {
            detail.put("reason", failure.getMessage());
            return failPending(item, engine, detail);
        }
        if (ConfirmationPolicy.expired(engine.by, item.confirmationDeadlineMs)) {
            return failPending(item, engine, detail);
        }
        return false;
    }

    private boolean observeWaypoints(l engine, Pending item) {
        List<Long> newlyConfirmed = new ArrayList<Long>();
        List<Long> invalidIds = new ArrayList<Long>();
        boolean build = "build".equals(item.request.verb);
        for (Long id : item.unitIds) {
            am unit = w.a(id.longValue(), false);
            if (!(unit instanceof y) || unit.bV || unit.ej || unit.bX != engine.bs) {
                invalidIds.add(id);
                continue;
            }
            boolean constructed = build && newConstruction(engine, item);
            if (constructed) {
                item.constructionIds.add(id);
            }
            if (item.confirmedIds.contains(id)) {
                if (build && !constructed && !matchingWaypoint((y) unit, item) && ((y) unit).av() == 0) {
                    Map<String, Object> detail = pendingDetail(item);
                    detail.put("error", "build_waypoint_disappeared_without_construction");
                    return failPending(item, engine, detail);
                }
                continue;
            }
            if (matchingWaypoint((y) unit, item)) {
                item.waypointIds.add(id);
            } else if ("move".equals(item.request.verb) && positionReached(engine, unit, item)) {
                item.positionIds.add(id);
            } else if (!constructed) {
                continue;
            }
            item.confirmedIds.add(id);
            newlyConfirmed.add(id);
        }
        if (!invalidIds.isEmpty()) {
            Map<String, Object> detail = pendingDetail(item);
            detail.put("invalid_unit_ids", invalidIds);
            return failPending(item, engine, detail);
        }
        if (!newlyConfirmed.isEmpty()) {
            Map<String, Object> detail = pendingDetail(item);
            detail.put("newly_confirmed_unit_ids", newlyConfirmed);
            runtime.receipt(item.request, engine, "accepted", item.confirmedIds.size(), null, detail);
        }
        if (item.confirmedIds.size() == item.unitIds.size()) {
            return !build || item.constructionIds.size() == item.unitIds.size();
        }
        if (ConfirmationPolicy.expired(engine.by, item.confirmationDeadlineMs)) {
            return failPending(item, engine, pendingDetail(item));
        }
        return false;
    }

    private Map<String, Object> pendingDetail(Pending item) {
        Map<String, Object> detail = new LinkedHashMap<String, Object>();
        detail.put("command_submitted", Boolean.TRUE);
        detail.put("submitted_game_ms", Long.valueOf(item.submittedGameMs));
        detail.put("confirmation_deadline_ms", Long.valueOf(item.confirmationDeadlineMs));
        detail.put("accepted_unit_ids", idsInOrder(item, item.confirmedIds));
        List<Long> unconfirmed = new ArrayList<Long>(item.unitIds);
        unconfirmed.removeAll(item.confirmedIds);
        detail.put("unconfirmed_unit_ids", unconfirmed);
        detail.put("partial", Boolean.valueOf(!item.confirmedIds.isEmpty() && !unconfirmed.isEmpty()));
        List<String> evidence = new ArrayList<String>();
        if (!item.waypointIds.isEmpty()) {
            evidence.add("waypoint");
        }
        if (!item.positionIds.isEmpty()) {
            evidence.add("position");
        }
        if (!item.constructionIds.isEmpty()) {
            evidence.add("new_construction");
        }
        detail.put("evidence", evidence);
        detail.put("waypoint_unit_ids", idsInOrder(item, item.waypointIds));
        detail.put("position_unit_ids", idsInOrder(item, item.positionIds));
        detail.put("construction_unit_ids", idsInOrder(item, item.constructionIds));
        return detail;
    }

    private List<Long> idsInOrder(Pending item, Set<Long> selected) {
        List<Long> result = new ArrayList<Long>();
        for (Long id : item.unitIds) {
            if (selected.contains(id)) {
                result.add(id);
            }
        }
        return result;
    }

    private boolean failPending(Pending item, l engine, Map<String, Object> detail) {
        detail.put("final_outcome", "unknown");
        Object error = detail.get("error");
        runtime.receipt(item.request, engine, "failed", item.confirmedIds.size(),
            error == null ? "acceptance_unconfirmed" : error.toString(), detail);
        return true;
    }

    private Map<Long, float[]> positions(List<y> units) {
        Map<Long, float[]> result = new LinkedHashMap<Long, float[]>();
        for (y unit : units) {
            result.put(Long.valueOf(unit.eh), new float[]{unit.eo, unit.ep});
        }
        return result;
    }

    private boolean positionReached(l engine, am unit, Pending item) {
        float[] initial = item.initialPositions.get(Long.valueOf(unit.eh));
        if (initial == null) {
            return false;
        }
        return ConfirmationPolicy.positionReached(
            StateSnapshots.gridX(engine, initial[0]), StateSnapshots.gridY(engine, initial[1]),
            StateSnapshots.gridX(engine, unit.eo), StateSnapshots.gridY(engine, unit.ep),
            StateSnapshots.gridX(engine, item.worldX), StateSnapshots.gridY(engine, item.worldY));
    }

    private boolean matchingWaypoint(y unit, Pending item) {
        for (int i = 0; i < unit.av(); i++) {
            au waypoint = unit.k(i);
            av expected = "build".equals(item.request.verb) ? av.c : av.a;
            if (waypoint.d() != expected) {
                continue;
            }
            if (Math.abs(waypoint.g() - item.worldX) > 0.01f
                || Math.abs(waypoint.h() - item.worldY) > 0.01f) {
                continue;
            }
            if (expected == av.c && waypoint.a() != item.buildType) {
                continue;
            }
            return true;
        }
        return false;
    }

    private boolean newConstruction(l engine, Pending item) {
        int gridX = StateSnapshots.gridX(engine, item.worldX);
        int gridY = StateSnapshots.gridY(engine, item.worldY);
        for (Object candidate : am.bF()) {
            if (!(candidate instanceof am)) {
                continue;
            }
            am unit = (am) candidate;
            if (unit.bV || unit.ej || unit.bX != engine.bs || item.buildingsBefore.contains(unit.eh)
                || unit.r() != item.buildType) {
                continue;
            }
            if (StateSnapshots.gridX(engine, unit.eo) == gridX
                && StateSnapshots.gridY(engine, unit.ep) == gridY) {
                return true;
            }
        }
        return false;
    }

    private Set<Long> buildingsAt(l engine, int gridX, int gridY) {
        Set<Long> result = new HashSet<Long>();
        for (Object candidate : am.bF()) {
            if (!(candidate instanceof am)) {
                continue;
            }
            am unit = (am) candidate;
            if (unit.bV || unit.ej || !unit.r().j()) {
                continue;
            }
            if (StateSnapshots.gridX(engine, unit.eo) == gridX
                && StateSnapshots.gridY(engine, unit.ep) == gridY) {
                result.add(Long.valueOf(unit.eh));
            }
        }
        return result;
    }

    private int actionCount(y factory, Object action) throws Exception {
        com.corrodinggames.rts.gameFramework.utility.m queue = GameReflect.queue(factory);
        if (queue == null) {
            return 0;
        }
        Object key = GameReflect.key(action);
        int count = 0;
        for (Object item : queue) {
            if (GameReflect.queueItemMatches(item, key)) {
                count++;
            }
        }
        return count;
    }

    private void setAction(e command, Object action) throws Exception {
        if (setAction == null) {
            Class<?> actionIdClass = Class.forName("com.corrodinggames.rts.game.units.a.c");
            setAction = e.class.getMethod("a", actionIdClass);
        }
        setAction.invoke(command, GameReflect.key(action));
    }

    private Object action(y unit, String id) throws Exception {
        return GameReflect.action(unit, id);
    }

    private y ownOrderable(l engine, long id, boolean mustBeDelegated) {
        am unit = w.a(id, false);
        if (!(unit instanceof y) || unit.bV || unit.ej || unit.bX != engine.bs) {
            throw new IllegalArgumentException("unit is missing, dead, not orderable, or not ours: " + id);
        }
        if (mustBeDelegated && !delegated.contains(Long.valueOf(id))) {
            throw new IllegalArgumentException("unit is not delegated: " + id);
        }
        if (unit.cW()) {
            throw new IllegalArgumentException("game forbids player orders for unit: " + id);
        }
        return (y) unit;
    }

    private List<Long> ids(Map<String, Object> payload, String key) {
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

    private int[] grid(CommandRequest request, l engine) {
        long x = CommandRequest.integer(request.payload, "x");
        long y = CommandRequest.integer(request.payload, "y");
        if (x < 0 || y < 0 || x >= engine.bL.C || y >= engine.bL.D) {
            throw new IllegalArgumentException("target grid is outside the map");
        }
        return new int[]{(int) x, (int) y};
    }

    private void submissionFailed(CommandRequest request, l engine, Throwable failure) {
        Log.error("engine command submission failed for request=" + request.requestId, failure);
        Map<String, Object> detail = new LinkedHashMap<String, Object>();
        detail.put("submission_attempted", Boolean.TRUE);
        detail.put("acceptance_confirmed", Boolean.FALSE);
        detail.put("final_outcome", "unknown");
        fail(request, engine, "submission_exception", detail);
    }

    private void fail(CommandRequest request, l engine, String error, Map<String, Object> detail) {
        runtime.receipt(request, engine, "failed", 0, error, detail);
    }
}
