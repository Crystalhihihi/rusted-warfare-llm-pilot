import json
import shutil
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path


REBUILD = Path(__file__).resolve().parents[1]
AGENT = REBUILD / "agent"
SRC = AGENT / "src" / "rw" / "rebuild" / "agent"


def source(name):
    return (SRC / name).read_text(encoding="utf-8")


def method(text, name, following):
    start = text.index(name)
    end = text.index(following, start)
    return text[start:end]


class JavaProtocolTests(unittest.TestCase):
    def test_strict_envelope_parser_and_json(self):
        javac = shutil.which("javac")
        java = shutil.which("java")
        self.assertIsNotNone(javac, "javac is required for protocol checks")
        self.assertIsNotNone(java, "java is required for protocol checks")
        harness = r'''package rw.rebuild.agent;

public final class ProtocolHarness {
    private static void check(boolean value, String message) {
        if (!value) {
            throw new AssertionError(message);
        }
    }

    private static void invalid(String json) {
        try {
            CommandRequest.parse(json);
            throw new AssertionError("accepted invalid command: " + json);
        } catch (IllegalArgumentException expected) {
        }
    }

    public static void main(String[] args) {
        String valid = "{\"type\":\"command\",\"request_id\":\"r-1\","
            + "\"task_id\":\"t-1\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":4,\"valid_until\":9,\"base_seq\":2,"
            + "\"match_id\":\"match-1\",\"payload\":{\"unit_ids\":[11,12],\"x\":7,\"y\":8}}";
        CommandRequest request = CommandRequest.parse(valid);
        check(request.requestId.equals("r-1"), "request id");
        check(request.taskId.equals("t-1"), "task id");
        check(request.actor.equals("land"), "actor");
        check(request.verb.equals("move"), "verb");
        check(request.createdGameS == 4 && request.validUntil == 9, "validity window");
        check(request.baseSeq == 2 && request.matchId.equals("match-1"), "version/match");
        check(request.payload.get("x") instanceof Long, "grid must remain integral");

        Object roundTrip = Json.parse("{\"text\":\"a\\n\\u4e2d\\u6587\\\"b\",\"ok\":true}");
        String encoded = Json.write(roundTrip);
        check(encoded.contains("\\n") && encoded.contains("\\\""), "JSON escaping");
        check(Json.write(Json.parse(encoded)).equals(encoded), "JSON round trip");

        invalid("{\"request_id\":\"a\",\"request_id\":\"b\"}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":1,\"base_seq\":0}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":1,\"valid_until\":2,\"base_seq\":1.5}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"system\",\"verb\":\"move\","
            + "\"created_game_s\":1,\"valid_until\":2,\"base_seq\":0}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":3,\"valid_until\":2,\"base_seq\":0}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":1,\"valid_until\":2,\"base_seq\":true}");
        invalid("{\"type\":\"oversize_command\"}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":1,\"valid_until\":2,\"base_seq\":0,}");
        invalid("{\"request_id\":\"r\",\"task_id\":\"t\",\"actor\":\"land\",\"verb\":\"move\","
            + "\"created_game_s\":1,\"valid_until\":2,\"base_seq\":0,"
            + "\"payload\":{\"x\":1,\"x\":2}}");
        System.out.println("protocol-ok");
    }
}
'''
        with tempfile.TemporaryDirectory(prefix="rw-agent-protocol-") as temporary:
            output = Path(temporary)
            harness_path = output / "rw" / "rebuild" / "agent" / "ProtocolHarness.java"
            harness_path.parent.mkdir(parents=True)
            harness_path.write_text(harness, encoding="utf-8")
            compiled = subprocess.run(
                [javac, "--release", "8", "-encoding", "UTF-8", "-d", str(output),
                 str(SRC / "Json.java"), str(SRC / "CommandRequest.java"), str(harness_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            ran = subprocess.run(
                [java, "-cp", str(output), "rw.rebuild.agent.ProtocolHarness"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn("protocol-ok", ran.stdout)

    def test_role_sequence_policy_and_build_payload_forms(self):
        javac = shutil.which("javac")
        java = shutil.which("java")
        harness = r'''package rw.rebuild.agent;

public final class CommandFormsHarness {
    private static void check(boolean value, String message) {
        if (!value) {
            throw new AssertionError(message);
        }
    }

    private static BuildPayload payload(String json) {
        return BuildPayload.parse(CommandRequest.object(Json.parse(json), "payload"), 20, 20);
    }

    private static void invalidBuild(String json) {
        try {
            payload(json);
            throw new AssertionError("accepted invalid build payload: " + json);
        } catch (IllegalArgumentException expected) {
        }
    }

    public static void main(String[] args) {
        for (String role : new String[]{"commander", "land", "build", "air", "navy"}) {
            check(CommandPolicy.baseSeqAllowed(role, 2, 3), role + " must accept older seq");
            check(CommandPolicy.baseSeqAllowed(role, 3, 3), role + " must accept current seq");
            check(!CommandPolicy.baseSeqAllowed(role, 4, 3), role + " must reject future seq");
        }
        check(!CommandPolicy.baseSeqAllowed("fast", 2, 3), "fast accepted stale seq");
        check(CommandPolicy.baseSeqAllowed("fast", 3, 3), "fast rejected current seq");
        check(!CommandPolicy.baseSeqAllowed("fast", 4, 3), "fast accepted future seq");
        check(!CommandPolicy.multiplayerCommandAllowed(false, true), "default multiplayer was allowed");
        check(CommandPolicy.multiplayerCommandAllowed(true, true), "explicit multiplayer was rejected");
        check(CommandPolicy.multiplayerCommandAllowed(false, false), "default offline was rejected");
        check(CommandPolicy.multiplayerCommandAllowed(true, false), "explicit offline was rejected");
        check(CommandPolicy.verbAllowedForActor("fast", "move"), "fast move rejected");
        for (String verb : new String[]{"delegate", "build", "buildq", "train", "upgrade", "attack"}) {
            check(!CommandPolicy.verbAllowedForActor("fast", verb), "fast verb allowed: " + verb);
        }
        check(CommandPolicy.verbAllowedForActor("build", "build"), "slow build rejected");
        check(CommandPolicy.verbAllowedForActor("build", "upgrade"), "slow upgrade rejected");
        check(CommandPolicy.verbAllowedForActor("land", "train"), "slow train rejected");

        BuildPayload array = payload("{\"builders\":[1,2],\"target\":[4,5],"
            + "\"action\":\"b_turret\",\"footprint_cells\":[[4,5],[5,5],[5,6]]}");
        check(array.builderIds.size() == 2, "array builder count");
        check(array.builderIds.get(0) == 1L && array.builderIds.get(1) == 2L, "array builder ids");
        check(array.gridX == 4 && array.gridY == 5, "array target");
        BuildPayload legacy = payload("{\"builder\":9,\"x\":3,\"y\":7,\"action\":\"b_turret\"}");
        check(legacy.builderIds.size() == 1 && legacy.builderIds.get(0) == 9L, "legacy builder");
        check(legacy.gridX == 3 && legacy.gridY == 7, "legacy target");

        invalidBuild("{\"builders\":[],\"target\":[4,5]}");
        invalidBuild("{\"builder\":1,\"builders\":[2],\"x\":4,\"y\":5}");
        invalidBuild("{\"builder\":1,\"builders\":[2],\"target\":[4,5]}");
        invalidBuild("{\"builders\":[1,2],\"target\":[4,5],\"x\":4,\"y\":5}");
        invalidBuild("{\"builders\":[1,2],\"x\":4,\"y\":5}");
        invalidBuild("{\"builder\":1,\"target\":[4,5],\"x\":4,\"y\":5}");
        invalidBuild("{\"builders\":[1,1],\"target\":[4,5]}");
        invalidBuild("{\"builders\":[1],\"target\":[4]}");
        invalidBuild("{\"builders\":[1],\"target\":[4,5.5]}");
        invalidBuild("{\"builders\":[1],\"target\":[20,5]}");
        invalidBuild("{\"builder\":0,\"x\":4,\"y\":5}");
        invalidBuild("{\"x\":4,\"y\":5}");
        invalidBuild("{\"builders\":[1],\"target\":[4,5],\"footprint_cells\":[]}");
        invalidBuild("{\"builders\":[1],\"target\":[4,5],\"footprint_cells\":[[4,5],[4,5]]}");
        invalidBuild("{\"builders\":[1],\"target\":[4,5],\"footprint_cells\":[[20,5]]}");
        invalidBuild("{\"builders\":[1],\"target\":[4,5],\"footprint_cells\":[[4,5.5]]}");
        System.out.println("command-forms-ok");
    }
}
'''
        with tempfile.TemporaryDirectory(prefix="rw-agent-command-forms-") as temporary:
            output = Path(temporary)
            harness_path = output / "rw" / "rebuild" / "agent" / "CommandFormsHarness.java"
            harness_path.parent.mkdir(parents=True)
            harness_path.write_text(harness, encoding="utf-8")
            compiled = subprocess.run(
                [javac, "--release", "8", "-encoding", "UTF-8", "-d", str(output),
                 str(SRC / "Json.java"), str(SRC / "CommandRequest.java"),
                 str(SRC / "CommandPolicy.java"), str(SRC / "BuildPayload.java"), str(harness_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            ran = subprocess.run(
                [java, "-cp", str(output), "rw.rebuild.agent.CommandFormsHarness"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn("command-forms-ok", ran.stdout)

    def test_confirmation_deadline_and_position_evidence(self):
        javac = shutil.which("javac")
        java = shutil.which("java")
        harness = r'''package rw.rebuild.agent;

public final class ConfirmationHarness {
    private static void check(boolean value, String message) {
        if (!value) {
            throw new AssertionError(message);
        }
    }

    public static void main(String[] args) {
        long deadline = ConfirmationPolicy.deadline(5000, 8);
        check(deadline == 7000, "two second grace was not applied");
        check(!ConfirmationPolicy.expired(5001, deadline), "next tick failed without evidence");
        check(!ConfirmationPolicy.expired(7000, deadline), "deadline was applied too early");
        check(ConfirmationPolicy.expired(7001, deadline), "deadline did not expire");
        long shorter = ConfirmationPolicy.deadline(5000, 6);
        check(shorter == 6000, "valid_until did not shorten the grace window");
        check(ConfirmationPolicy.expired(6001, shorter), "valid_until expiry was ignored");

        check(ConfirmationPolicy.positionReached(221, 130, 225, 130, 225, 130),
            "changed position at target was not accepted as evidence");
        check(!ConfirmationPolicy.positionReached(221, 130, 223, 131, 225, 130),
            "position outside target was accepted");
        check(!ConfirmationPolicy.positionReached(225, 130, 225, 130, 225, 130),
            "initial no-op was accepted as movement");
        check(!ConfirmationPolicy.positionReached(225, 130, 223, 131, 225, 130),
            "different initial and current positions outside target were accepted");
        System.out.println("confirmation-ok");
    }
}
'''
        with tempfile.TemporaryDirectory(prefix="rw-agent-confirmation-") as temporary:
            output = Path(temporary)
            harness_path = output / "rw" / "rebuild" / "agent" / "ConfirmationHarness.java"
            harness_path.parent.mkdir(parents=True)
            harness_path.write_text(harness, encoding="utf-8")
            compiled = subprocess.run(
                [javac, "--release", "8", "-encoding", "UTF-8", "-d", str(output),
                 str(SRC / "ConfirmationPolicy.java"), str(harness_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            ran = subprocess.run(
                [java, "-cp", str(output), "rw.rebuild.agent.ConfirmationHarness"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn("confirmation-ok", ran.stdout)

    def test_footprint_rect_math_and_unknown(self):
        javac = shutil.which("javac")
        java = shutil.which("java")
        harness = r'''package rw.rebuild.agent;

public final class FootprintHarness {
    private static void check(boolean value, String message) {
        if (!value) {
            throw new AssertionError(message);
        }
    }

    public static void main(String[] args) {
        Object multi = FootprintPolicy.of(-1, -1, 1, 2);
        java.util.Map<?, ?> cells = (java.util.Map<?, ?>) multi;
        check(cells.get("w").equals(3), "multi-cell width");
        check(cells.get("h").equals(4), "multi-cell height");
        check(cells.get("ox").equals(-1), "x offset");
        check(cells.get("oy").equals(-1), "y offset");
        check(FootprintPolicy.matches(java.util.Arrays.asList(3, 4),
            (java.util.Map<String, Object>) multi), "matching real footprint was rejected");
        check(!FootprintPolicy.matches(java.util.Arrays.asList(2, 2),
            (java.util.Map<String, Object>) multi), "guessed footprint was accepted");
        Object single = FootprintPolicy.of(0, 0, 0, 0);
        java.util.Map<?, ?> one = (java.util.Map<?, ?>) single;
        check(one.get("w").equals(1) && one.get("h").equals(1), "real one-cell rect");
        check(one.get("ox").equals(0) && one.get("oy").equals(0), "zero offset");
        check(FootprintPolicy.of(0, 0, -1, 0).equals("unknown"), "invalid width was defaulted");
        check(FootprintPolicy.of(0, 0, 0, -1).equals("unknown"), "invalid height was defaulted");
        System.out.println("footprint-ok");
    }
}
'''
        with tempfile.TemporaryDirectory(prefix="rw-agent-footprint-") as temporary:
            output = Path(temporary)
            harness_path = output / "rw" / "rebuild" / "agent" / "FootprintHarness.java"
            harness_path.parent.mkdir(parents=True)
            harness_path.write_text(harness, encoding="utf-8")
            compiled = subprocess.run(
                [javac, "--release", "8", "-encoding", "UTF-8", "-d", str(output),
                 str(SRC / "FootprintPolicy.java"), str(harness_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            ran = subprocess.run(
                [java, "-cp", str(output), "rw.rebuild.agent.FootprintHarness"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn("footprint-ok", ran.stdout)

    def test_real_loopback_ndjson_and_single_writer_rejection(self):
        javac = shutil.which("javac")
        java = shutil.which("java")
        harness = r'''package rw.rebuild.agent;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.charset.StandardCharsets;

public final class SocketHarness {
    public static void main(String[] args) throws Exception {
        int port = Integer.parseInt(args[0]);
        Path report = Paths.get(args[1]);
        final boolean multiplayerAllowed = Boolean.parseBoolean(args[2]);
        MatchProvider match = new MatchProvider() {
            @Override
            public String currentMatchId() {
                return "match-offline";
            }

            @Override
            public boolean multiplayerAllowed() {
                return multiplayerAllowed;
            }
        };
        NdjsonServer server = new NdjsonServer(port, match);
        if (!server.start()) {
            throw new AssertionError("bind failed");
        }
        System.out.println("ready");
        System.out.flush();
        long deadline = System.currentTimeMillis() + 8000;
        while (System.currentTimeMillis() < deadline) {
            NdjsonServer.InboundLine line = server.poll();
            if (line != null) {
                Files.write(report, (line.text + "\n" + line.matchId + "\n")
                    .getBytes(StandardCharsets.UTF_8));
                return;
            }
            Thread.sleep(10);
        }
        throw new AssertionError("socket command was not queued");
    }
}
'''
        with tempfile.TemporaryDirectory(prefix="rw-agent-socket-") as temporary:
            output = Path(temporary)
            harness_path = output / "rw" / "rebuild" / "agent" / "SocketHarness.java"
            harness_path.parent.mkdir(parents=True)
            harness_path.write_text(harness, encoding="utf-8")
            compiled = subprocess.run(
                [javac, "--release", "8", "-encoding", "UTF-8", "-d", str(output),
                 str(SRC / "Json.java"), str(SRC / "Log.java"), str(SRC / "MatchProvider.java"),
                 str(SRC / "NdjsonServer.java"), str(harness_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            for allowed in (False, True):
                with self.subTest(multiplayer_allowed=allowed):
                    with socket.socket() as probe:
                        probe.bind(("127.0.0.1", 0))
                        port = probe.getsockname()[1]
                    report = output / ("inbound-" + str(allowed).lower() + ".txt")
                    process = subprocess.Popen(
                        [java, "-cp", str(output), "rw.rebuild.agent.SocketHarness",
                         str(port), str(report), str(allowed).lower()],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    try:
                        self.assertEqual(process.stdout.readline().strip(), "ready")
                        with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
                            reader = client.makefile("r", encoding="utf-8")
                            hello = json.loads(reader.readline())
                            self.assertEqual(hello["type"], "hello")
                            self.assertIs(hello["multiplayer_allowed"], allowed)
                            self.assertEqual(hello["receipt_stages"], ["received", "accepted", "failed"])
                            self.assertIn("upgrade", hello["verbs"])
                            self.assertNotIn("done", hello["receipt_stages"])
                            with socket.create_connection(("127.0.0.1", port), timeout=3) as second:
                                second_reader = second.makefile("r", encoding="utf-8")
                                rejection = json.loads(second_reader.readline())
                                self.assertEqual(rejection["error"], "single_writer_active")
                            client.sendall(b'{"probe":1}\n')
                            remaining, errors = process.communicate(timeout=10)
                            self.assertEqual(process.returncode, 0, remaining + errors)
                        self.assertEqual(report.read_text(encoding="utf-8").splitlines(),
                                         ['{"probe":1}', "match-offline"])
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=5)

    def test_tick_callback_alternates_queues_without_busy_loop_or_loss(self):
        javac = shutil.which("javac")
        java = shutil.which("java")
        engine_stub = r'''package com.corrodinggames.rts.gameFramework;

import java.util.concurrent.ConcurrentLinkedQueue;

public final class l {
    public int bx;
    public final ConcurrentLinkedQueue<Runnable> pending = new ConcurrentLinkedQueue<Runnable>();

    public void a(Runnable runnable) {
        pending.offer(runnable);
    }
}
'''
        runtime_stub = r'''package rw.rebuild.agent;

final class GameRuntime {
    int ticks;
    boolean stopped;

    void onGameTick() {
        ticks++;
    }

    void tickCallbackStopped(GameTickObject callback) {
        stopped = true;
    }
}
'''
        harness = r'''package rw.rebuild.agent;

import com.corrodinggames.rts.gameFramework.l;
import java.util.concurrent.ConcurrentLinkedQueue;

public final class TickQueueHarness {
    private static void check(boolean value, String message) {
        if (!value) {
            throw new AssertionError(message);
        }
    }

    public static void main(String[] args) throws InterruptedException {
        ConcurrentLinkedQueue<Runnable> logic = new ConcurrentLinkedQueue<Runnable>();
        l engine = new l();
        GameRuntime runtime = new GameRuntime();
        GameTickObject callback = new GameTickObject(runtime, engine, logic);
        logic.offer(callback);
        for (int frame = 0; frame < 4; frame++) {
            check(logic.poll() == callback, "logic callback disappeared at frame " + frame);
            callback.run();
            check(logic.isEmpty(), "logic queue would never drain");
            check(engine.pending.poll() == callback, "deferred callback was not scheduled");
            callback.run();
            engine.pending.clear();
            check(logic.size() == 1 && logic.peek() == callback, "next-frame callback was lost");
        }
        check(runtime.ticks == 4, "game tick did not run once per frame");
        check(!runtime.stopped, "callback unexpectedly stopped");
        check(callback.attachedAndCurrent(engine, logic), "callback lost its attachment identity");
        check(!callback.attachedAndCurrent(new l(), logic), "different engine was treated as the same callback");
        check(!callback.attachedAndCurrent(engine, new ConcurrentLinkedQueue<Runnable>()), "replacement queue was treated as the old callback");
        engine.bx++;
        check(callback.attachedAndCurrent(engine, logic), "normal scheduling tolerance was not preserved");
        Thread.sleep(1100);
        check(!callback.attachedAndCurrent(engine, logic), "callback removed from a running game looked healthy");
        callback.run();
        check(callback.attachedAndCurrent(engine, logic), "callback did not record the current game tick");
        logic.clear();
        engine.pending.clear();
        callback.stop();
        callback.run();
        check(logic.isEmpty() && engine.pending.isEmpty(), "stopped old callback was rescheduled");
        check(runtime.ticks == 5 && runtime.stopped, "stopped old callback still accessed the game");
        System.out.println("tick-queue-ok");
    }
}
'''
        with tempfile.TemporaryDirectory(prefix="rw-agent-tick-queue-") as temporary:
            output = Path(temporary)
            package = output / "rw" / "rebuild" / "agent"
            package.mkdir(parents=True)
            engine_package = output / "com" / "corrodinggames" / "rts" / "gameFramework"
            engine_package.mkdir(parents=True)
            engine_path = engine_package / "l.java"
            runtime_path = package / "GameRuntime.java"
            harness_path = package / "TickQueueHarness.java"
            engine_path.write_text(engine_stub, encoding="utf-8")
            runtime_path.write_text(runtime_stub, encoding="utf-8")
            harness_path.write_text(harness, encoding="utf-8")
            compiled = subprocess.run(
                [javac, "--release", "8", "-encoding", "UTF-8", "-d", str(output),
                 str(SRC / "Log.java"), str(SRC / "GameTickObject.java"),
                 str(engine_path), str(runtime_path), str(harness_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
            ran = subprocess.run(
                [java, "-cp", str(output), "rw.rebuild.agent.TickQueueHarness"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn("tick-queue-ok", ran.stdout)


class AgentStaticProtocolTests(unittest.TestCase):
    def test_every_java_source_is_in_the_real_build(self):
        actual = {path.relative_to(AGENT).as_posix() for path in (AGENT / "src").rglob("*.java")}
        listed = set((AGENT / "sources.txt").read_text(encoding="utf-8").splitlines())
        self.assertEqual(actual, listed)

    def test_envelope_and_receipt_fields_are_explicit(self):
        request = source("CommandRequest.java")
        for field in ("request_id", "task_id", "actor", "verb", "created_game_s",
                      "valid_until", "base_seq", "payload"):
            self.assertIn('"' + field + '"', request)
        runtime = source("GameRuntime.java")
        for field in ("request_id", "task_id", "match_id", "stage", "game_s", "game_ms",
                      "tick", "base_seq", "valid_until", "accepted_count"):
            self.assertIn('line.put("' + field + '"', runtime)

    def test_only_game_commands_can_enter_the_engine_command_buffer(self):
        writers = []
        for path in SRC.glob("*.java"):
            text = path.read_text(encoding="utf-8")
            if "engine.cf.b(" in text:
                writers.append(path.name)
        self.assertEqual(writers, ["GameCommands.java"])
        commands = source("GameCommands.java")
        self.assertEqual(commands.count("engine.cf.b("), 4)
        self.assertNotIn("command.k()", commands)
        self.assertNotIn("addTransformer", source("Agent.java"))

    def test_submission_methods_never_emit_accepted(self):
        commands = source("GameCommands.java")
        move = method(commands, "private void move(", "private void build(")
        build = method(commands, "private void build(", "private void train(")
        train = method(commands, "private void train(", "void observe(")
        for body in (move, build, train):
            self.assertNotIn('"accepted"', body)
            self.assertNotIn('"done"', body)
        self.assertIn('"accepted", item.confirmedIds.size()', method(
            commands, "private boolean observeWaypoints(", "private boolean matchingWaypoint("))
        self.assertIn('"accepted", 1', method(
            commands, "private boolean observeTrain(", "private boolean observeWaypoints("))

    def test_upgrade_selects_explicit_building_and_confirms_its_action_queue(self):
        commands = source("GameCommands.java")
        handle = method(commands, "void handle(", "private void delegate(")
        upgrade = method(commands, "private void upgrade(", "void observe(")
        self.assertIn("upgrade(request, engine)", handle)
        self.assertIn('CommandRequest.integer(request.payload, "target_unit_id")', upgrade)
        self.assertIn('CommandRequest.string(request.payload, "building", true)', upgrade)
        self.assertIn("ownOrderable(engine, targetId, true)", upgrade)
        self.assertIn("target.r().j()", upgrade)
        self.assertIn("target.cm < 1.0f", upgrade)
        self.assertIn("StateSnapshots.gridX(engine, target.eo)", upgrade)
        self.assertIn("StateSnapshots.gridY(engine, target.ep)", upgrade)
        self.assertIn("GameReflect.available(action, target)", upgrade)
        self.assertIn("buildingId.equals(upgradeType.i())", upgrade)
        self.assertIn("GameReflect.queue(target) == null", upgrade)
        self.assertIn("command.a(target)", upgrade)
        self.assertIn("setAction(command, action)", upgrade)
        self.assertNotIn("command.a(builder", upgrade)
        self.assertNotIn('"accepted"', upgrade)
        self.assertNotIn('"done"', upgrade)

        queued = method(commands, "private boolean observeUpgrade(",
                        "private boolean observeWaypoints(")
        self.assertIn("actionCount(target, action)", queued)
        self.assertIn("after > item.actionCountBefore", queued)
        self.assertIn('"evidence", "upgrade_queue"', queued)
        self.assertIn('"accepted_unit_ids", item.unitIds', queued)
        self.assertIn('"accepted", 1', queued)
        self.assertNotIn('"done"', queued)
        server = source("NdjsonServer.java")
        self.assertIn(
            'hello.put("verbs", Arrays.asList("delegate", "move", "build", "train", "upgrade"))',
            server,
        )

    def test_duplicate_expiry_and_match_reset_precede_execution(self):
        commands = source("GameCommands.java")
        handle = method(commands, "void handle(", "private void delegate(")
        self.assertLess(handle.index("requestIds.add(request.requestId)"), handle.index("move(request, engine)"))
        self.assertLess(handle.index("gameS < request.createdGameS"), handle.index("move(request, engine)"))
        self.assertLess(handle.index("gameS > request.validUntil"), handle.index("move(request, engine)"))
        self.assertLess(handle.index("CommandPolicy.baseSeqAllowed"), handle.index("move(request, engine)"))
        self.assertIn('"future_base_seq"', handle)
        self.assertIn('"stale_base_seq"', handle)
        self.assertIn("line.matchId.equals(runtime.currentMatchId())", handle)
        self.assertIn('"executed_again", Boolean.FALSE', handle)
        reset = method(commands, "void reset(", "void handle(")
        self.assertIn("pending.clear()", reset)
        self.assertIn("requestIds.clear()", reset)
        self.assertIn("delegated.clear()", reset)

    def test_delegate_unions_ids_and_counts_only_the_current_request(self):
        commands = source("GameCommands.java")
        delegate = method(commands, "private void delegate(", "private void move(")
        self.assertNotIn("delegated.clear()", delegate)
        self.assertIn("delegated.addAll(requested)", delegate)
        self.assertLess(delegate.index("ownOrderable(engine, id.longValue(), false)"),
                        delegate.index("delegated.addAll(requested)"))
        self.assertIn('detail.put("delegated_unit_ids", new ArrayList<Long>(requested))', delegate)
        self.assertIn('detail.put("all_delegated_unit_ids", new ArrayList<Long>(delegated))', delegate)
        self.assertIn('"accepted", requested.size()', delegate)

    def test_snapshot_actions_cover_all_own_units_but_not_other_teams(self):
        snapshots = source("StateSnapshots.java")
        unit = method(snapshots, "private static Map<String, Object> unit(",
                      "private static Object footprint(")
        self.assertIn('if (own) {\n            result.put("actions", GameReflect.actionIds(unit));', unit)
        self.assertNotIn("if (own && delegated)", unit)
        self.assertIn("allies.add(unit(engine, unit, false, false))", snapshots)
        self.assertIn("enemies.add(unit(engine, unit, false, false))", snapshots)

    def test_slow_layers_accept_old_seq_and_fast_only_moves_at_current_seq(self):
        policy = source("CommandPolicy.java")
        commands = source("GameCommands.java")
        handle = method(commands, "void handle(", "private void delegate(")
        move = method(commands, "private void move(", "private void build(")
        self.assertIn("baseSeq > currentSeq", policy)
        self.assertIn('!"fast".equals(actor) || baseSeq == currentSeq', policy)
        self.assertIn('return !"fast".equals(actor) || "move".equals(verb)', policy)
        self.assertIn('"unsupported_verb_fast"', handle)
        self.assertNotIn("fast_layer_not_in_vertical_slice", handle)
        self.assertIn('ids(request.payload, "unit_ids")', move)
        self.assertIn("ownOrderable(engine, id.longValue(), true)", move)

    def test_multi_builder_build_uses_one_command_and_per_unit_receipts(self):
        payload = source("BuildPayload.java")
        commands = source("GameCommands.java")
        build = method(commands, "private void build(", "private void train(")
        observe = method(commands, "private boolean observeWaypoints(",
                         "private boolean matchingWaypoint(")
        self.assertIn("use exactly one of builder or builders", payload)
        self.assertIn("target cannot be combined with x/y", payload)
        self.assertIn('"builders"', payload)
        self.assertIn('"target"', payload)
        self.assertIn("footprint_cells must be a non-empty array", payload)
        self.assertIn("BuildPayload.parse(request.payload", build)
        self.assertIn("for (Long id : input.builderIds)", build)
        self.assertIn("ownOrderable(engine, id.longValue(), true)", build)
        self.assertIn("GameReflect.available(action, builder)", build)
        self.assertIn("buildType != actionType", build)
        self.assertEqual(build.count("engine.cf.b("), 1)
        self.assertIn("pending.add(new Pending(request, input.builderIds", build)
        self.assertIn("GameReflect.footprint(buildType)", build)
        self.assertIn("FootprintPolicy.matches(request.payload.get(\"footprint\"), footprint)", build)
        self.assertIn("StateSnapshots.worldX(engine, centerX)", build)
        self.assertIn("StateSnapshots.worldY(engine, centerY)", build)
        self.assertIn("input.gridX - ((Number) footprint.get(\"ox\"))", build)
        self.assertIn("input.gridY - ((Number) footprint.get(\"oy\"))", build)
        self.assertIn('"accepted", item.confirmedIds.size()', observe)
        self.assertIn('"accepted_unit_ids", idsInOrder(item, item.confirmedIds)', observe)
        self.assertIn('"unconfirmed_unit_ids", unconfirmed', observe)
        self.assertIn('"failed", item.confirmedIds.size()', observe)
        self.assertIn("boolean constructed = build && newConstruction(engine, item)", observe)
        self.assertIn('"build_waypoint_disappeared_without_construction"', observe)

    def test_pending_waits_for_evidence_and_accepts_only_inside_grace(self):
        commands = source("GameCommands.java")
        observe = method(commands, "void observe(", "private boolean observeTrain(")
        waypoints = method(commands, "private boolean observeWaypoints(",
                           "private boolean matchingWaypoint(")
        failure = method(commands, "private boolean failPending(",
                         "private Map<Long, float[]> positions(")
        self.assertIn("final long submittedGameMs", commands)
        self.assertIn("final long confirmationDeadlineMs", commands)
        self.assertIn("final Map<Long, float[]> initialPositions", commands)
        self.assertIn("ConfirmationPolicy.expired", observe)
        self.assertLess(observe.index("ConfirmationPolicy.expired"), observe.index("boolean finished"))
        self.assertIn("if (finished)", observe)
        self.assertIn("if (!newlyConfirmed.isEmpty())", waypoints)
        self.assertIn("positionReached(engine, unit, item)", waypoints)
        self.assertIn("invalid_unit_ids", waypoints)
        self.assertIn('"accepted", item.confirmedIds.size()', waypoints)
        self.assertIn('"position_unit_ids"', waypoints)
        self.assertIn('"waypoint_unit_ids"', waypoints)
        self.assertIn('"construction_unit_ids"', waypoints)
        self.assertIn("return false", waypoints)
        self.assertIn('"final_outcome", "unknown"', failure)
        self.assertIn('"failed", item.confirmedIds.size()', failure)
        self.assertIn("positions(units)", commands)
        self.assertIn("positions(builders)", commands)
        self.assertIn("engine.by", commands)

    def test_multiplayer_defaults_off_and_private_entry_opts_in(self):
        agent = source("Agent.java")
        runtime = source("GameRuntime.java")
        commands = source("GameCommands.java")
        handle = method(commands, "void handle(", "private void delegate(")
        policy = source("CommandPolicy.java")
        server = source("NdjsonServer.java")
        private_launcher = (REBUILD / "tools" / "run-with-agent.bat").read_text(encoding="utf-8")
        public_launcher = (REBUILD / "tools" / "run-with-agent-public.bat").read_text(encoding="utf-8")
        self.assertIn("boolean allowMultiplayer = false", agent)
        self.assertIn('"allowMultiplayer".equals(key)', agent)
        self.assertIn("new GameRuntime(allowMultiplayer)", agent)
        self.assertIn("this(false)", runtime)
        self.assertIn("boolean multiplayerAllowed()", runtime)
        self.assertIn("return !networkGame || allowMultiplayer", policy)
        self.assertIn('"multiplayer_disabled"', handle)
        self.assertNotIn("multiplayer_unverified", commands)
        self.assertLess(handle.index("multiplayerCommandAllowed"), handle.index('"delegate".equals'))
        self.assertIn('hello.put("multiplayer_allowed", Boolean.valueOf(runtime.multiplayerAllowed()))', server)
        self.assertIn("allowMultiplayer=true", private_launcher)
        self.assertIn('if /I not "%~1"=="public"', private_launcher)
        self.assertIn("%AGENT_JAR%=%AGENT_OPTIONS%", private_launcher)
        self.assertNotIn("allowMultiplayer", public_launcher)
        self.assertIn('run-with-agent.bat" public', public_launcher)
        self.assertIn("rw-rebuild-agent.jar", private_launcher)

    def test_tick_callback_never_mutates_game_object_lists_from_bootstrap(self):
        tick = source("GameTickObject.java")
        runtime = source("GameRuntime.java")
        ensure = method(runtime, "private void ensureTickScheduled(",
                        "private java.util.concurrent.ConcurrentLinkedQueue<Runnable> logicQueue(")
        self.assertIn("implements Runnable", tick)
        self.assertNotIn("extends w", tick)
        self.assertNotIn("extends com.corrodinggames.rts.gameFramework.w", tick)
        self.assertNotIn("tickObject.a()", runtime)
        self.assertNotIn("synchronized (engine.aj)", runtime)
        self.assertNotIn("lastCallbackTick", runtime)
        self.assertNotIn("ensureGameThreadAttached", runtime)
        self.assertNotIn("120", ensure)
        self.assertIn('getDeclaredField("k")', runtime)
        self.assertIn("queue.offer(tickObject)", ensure)
        self.assertEqual(tick.count("logicQueue.offer(this)"), 1)
        self.assertIn("engine.a(this)", tick)
        self.assertIn("if (logicPhase)", tick)
        self.assertIn("runtime.onGameTick()", tick)
        self.assertIn("synchronizeMatch(engine)", runtime)

    def test_buildq_and_zero_accepted_cannot_be_successful(self):
        commands = source("GameCommands.java")
        buildq = method(commands, 'if ("buildq".equals(request.verb))',
                        'if (!"move".equals(request.verb)')
        self.assertIn("unsupported_verb_buildq", buildq)
        self.assertNotIn("pending.add", buildq)
        fail = method(commands, "private void fail(", "}")
        self.assertIn('"failed", 0', fail)
        for path in SRC.glob("*.java"):
            self.assertNotIn('"stage", "done"', path.read_text(encoding="utf-8"))

    def test_snapshot_footprint_uses_engine_rect_and_never_defaults_unknown(self):
        snapshots = source("StateSnapshots.java")
        footprint = method(snapshots, "private static Object footprint(",
                           "private static String domain(")
        policy = source("FootprintPolicy.java")
        reflect = source("GameReflect.java")
        metadata = method(reflect, "static synchronized Map<String, Object> footprint(",
                          "static boolean available(")
        self.assertIn(".cY", metadata)
        self.assertNotIn("type.a()", metadata)
        details = method(reflect, "static List<Map<String, Object>> actionDetails(",
                         "@SuppressWarnings")
        self.assertIn('detail.put("footprint", "unknown")', details)
        self.assertIn("catch (Exception failure)", details)
        self.assertIn('result.put("footprint", footprint(unit))', snapshots)
        self.assertIn("unit.cd()", footprint)
        self.assertIn("FootprintPolicy.of(rect.a, rect.b, rect.c, rect.d)", footprint)
        self.assertIn("rect == null", footprint)
        self.assertIn('return "unknown"', footprint)
        self.assertIn("catch (Throwable ignored)", footprint)
        self.assertIn("right - left + 1", policy)
        self.assertIn("bottom - top + 1", policy)
        self.assertIn("width <= 0 || height <= 0", policy)
        self.assertIn('return "unknown"', policy)

    def test_snapshot_domains_follow_engine_movement_without_type_name_guesses(self):
        snapshots = source("StateSnapshots.java")
        domain = method(snapshots, "private static String domain(",
                        "private static String movement(")
        movement = method(snapshots, "private static String movement(",
                          "private static String waypointKind(")
        self.assertIn('result.put("domain", domain(type))', snapshots)
        self.assertIn('result.put("movement", movement(type))', snapshots)
        self.assertLess(domain.index("type.j() || type.l()"), domain.index("type.o()"))
        self.assertIn('return "build"', domain)
        self.assertIn("if (movement == ao.d)", domain)
        self.assertIn('return "air"', domain)
        self.assertIn("movement == ao.e", domain)
        self.assertIn('return "navy"', domain)
        self.assertIn("movement == ao.b || movement == ao.f || movement == ao.g || movement == ao.h", domain)
        self.assertIn('return "land"', domain)
        self.assertIn('return "unknown"', domain)
        self.assertIn("movement.name()", movement)
        self.assertIn('return "unknown"', movement)
        self.assertIn("catch (Throwable ignored)", domain)
        self.assertIn("catch (Throwable ignored)", movement)

    def test_snapshots_use_game_seconds_grid_and_fair_visibility(self):
        runtime = source("GameRuntime.java")
        snapshots = source("StateSnapshots.java")
        self.assertIn("Math.max(0, engine.by) / 1000L", runtime)
        self.assertIn("gameS != lastSnapshotSecond", runtime)
        self.assertIn("worldX * engine.bL.r", snapshots)
        self.assertIn("worldY * engine.bL.s", snapshots)
        self.assertIn("unit.d(team)", snapshots)
        self.assertIn("visible_enemies", snapshots)
        self.assertIn("delegated_unit_ids", snapshots)
        self.assertIn("production_queue", snapshots)

    def test_build_and_launcher_use_only_the_new_agent(self):
        build = (AGENT / "build.sh").read_text(encoding="utf-8")
        launcher = (REBUILD / "tools" / "run-with-agent.bat").read_text(encoding="utf-8")
        manifest = (AGENT / "manifest.txt").read_text(encoding="utf-8")
        self.assertIn("BASH_SOURCE[0]", build)
        self.assertIn("javac --release 8", build)
        self.assertIn("jar cfm", build)
        self.assertIn(' -nt "$class"', build)
        self.assertIn(' -nt "$OUT_JAR"', build)
        self.assertIn("Premain-Class: rw.rebuild.agent.Agent", manifest)
        self.assertIn("rw-rebuild-agent.jar", launcher)
        self.assertNotIn("\\agent\\dist\\rw-agent.jar", launcher)
        self.assertIn("single_writer_active", source("NdjsonServer.java"))
        self.assertIn("public String currentMatchId()", source("GameRuntime.java"))
        self.assertIn("NDJSON bind failed; game-thread command entry was not started", source("Agent.java"))


if __name__ == "__main__":
    unittest.main()
