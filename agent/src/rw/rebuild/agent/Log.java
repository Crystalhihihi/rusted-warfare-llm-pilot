package rw.rebuild.agent;

import java.io.IOException;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.nio.file.StandardOpenOption;
import java.time.Instant;

final class Log {
    private static volatile Path path;

    private Log() {
    }

    static void init(String value) {
        path = Paths.get(value).toAbsolutePath().normalize();
        try {
            Path parent = path.getParent();
            if (parent != null) {
                Files.createDirectories(parent);
            }
        } catch (IOException failure) {
            System.err.println("rw-rebuild-agent log setup failed: " + failure);
        }
    }

    static synchronized void info(String message) {
        write("INFO", message, null);
    }

    static synchronized void error(String message, Throwable failure) {
        write("ERROR", message, failure);
    }

    private static void write(String level, String message, Throwable failure) {
        StringBuilder line = new StringBuilder(Instant.now().toString());
        line.append(' ').append(level).append(' ').append(message).append('\n');
        if (failure != null) {
            StringWriter stack = new StringWriter();
            failure.printStackTrace(new PrintWriter(stack));
            line.append(stack.toString());
        }
        String text = line.toString();
        System.err.print(text);
        Path target = path;
        if (target != null) {
            try {
                Files.write(target, text.getBytes(StandardCharsets.UTF_8),
                    StandardOpenOption.CREATE, StandardOpenOption.WRITE, StandardOpenOption.APPEND);
            } catch (IOException ignored) {
            }
        }
    }
}
