package rw.rebuild.agent;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

final class Json {
    private Json() {
    }

    static Object parse(String text) {
        Parser parser = new Parser(text);
        Object value = parser.value(0);
        parser.space();
        if (parser.position != text.length()) {
            throw parser.error("trailing data");
        }
        return value;
    }

    static String write(Object value) {
        StringBuilder output = new StringBuilder(256);
        append(output, value);
        return output.toString();
    }

    private static void append(StringBuilder output, Object value) {
        if (value == null) {
            output.append("null");
        } else if (value instanceof String || value instanceof Character) {
            string(output, String.valueOf(value));
        } else if (value instanceof Boolean) {
            output.append(value.toString());
        } else if (value instanceof Byte || value instanceof Short || value instanceof Integer
            || value instanceof Long) {
            output.append(value.toString());
        } else if (value instanceof Float || value instanceof Double) {
            double number = ((Number) value).doubleValue();
            if (Double.isNaN(number) || Double.isInfinite(number)) {
                throw new IllegalArgumentException("non-finite number");
            }
            output.append(value.toString());
        } else if (value instanceof Map) {
            output.append('{');
            boolean first = true;
            for (Object entryObject : ((Map<?, ?>) value).entrySet()) {
                Map.Entry<?, ?> entry = (Map.Entry<?, ?>) entryObject;
                if (!(entry.getKey() instanceof String)) {
                    throw new IllegalArgumentException("JSON object key is not a string");
                }
                if (!first) {
                    output.append(',');
                }
                first = false;
                string(output, (String) entry.getKey());
                output.append(':');
                append(output, entry.getValue());
            }
            output.append('}');
        } else if (value instanceof Iterable) {
            output.append('[');
            boolean first = true;
            for (Object item : (Iterable<?>) value) {
                if (!first) {
                    output.append(',');
                }
                first = false;
                append(output, item);
            }
            output.append(']');
        } else if (value.getClass().isArray()) {
            output.append('[');
            int length = java.lang.reflect.Array.getLength(value);
            for (int i = 0; i < length; i++) {
                if (i > 0) {
                    output.append(',');
                }
                append(output, java.lang.reflect.Array.get(value, i));
            }
            output.append(']');
        } else if (value instanceof Enum) {
            string(output, ((Enum<?>) value).name());
        } else {
            throw new IllegalArgumentException("unsupported JSON value: " + value.getClass());
        }
    }

    private static void string(StringBuilder output, String value) {
        output.append('"');
        for (int i = 0; i < value.length(); i++) {
            char character = value.charAt(i);
            switch (character) {
                case '"':
                    output.append("\\\"");
                    break;
                case '\\':
                    output.append("\\\\");
                    break;
                case '\b':
                    output.append("\\b");
                    break;
                case '\f':
                    output.append("\\f");
                    break;
                case '\n':
                    output.append("\\n");
                    break;
                case '\r':
                    output.append("\\r");
                    break;
                case '\t':
                    output.append("\\t");
                    break;
                default:
                    if (character < 0x20) {
                        output.append(String.format("\\u%04x", Integer.valueOf(character)));
                    } else {
                        output.append(character);
                    }
            }
        }
        output.append('"');
    }

    private static final class Parser {
        private final String text;
        private int position;

        Parser(String text) {
            if (text == null) {
                throw new IllegalArgumentException("JSON text is null");
            }
            this.text = text;
        }

        Object value(int depth) {
            if (depth > 64) {
                throw error("nesting too deep");
            }
            space();
            if (position >= text.length()) {
                throw error("expected a value");
            }
            char character = text.charAt(position);
            if (character == '{') {
                return object(depth + 1);
            }
            if (character == '[') {
                return array(depth + 1);
            }
            if (character == '"') {
                return string();
            }
            if (character == 't') {
                literal("true");
                return Boolean.TRUE;
            }
            if (character == 'f') {
                literal("false");
                return Boolean.FALSE;
            }
            if (character == 'n') {
                literal("null");
                return null;
            }
            if (character == '-' || (character >= '0' && character <= '9')) {
                return number();
            }
            throw error("unexpected character");
        }

        private Map<String, Object> object(int depth) {
            position++;
            LinkedHashMap<String, Object> result = new LinkedHashMap<String, Object>();
            space();
            if (take('}')) {
                return result;
            }
            while (true) {
                space();
                if (position >= text.length() || text.charAt(position) != '"') {
                    throw error("expected an object key");
                }
                String key = string();
                if (result.containsKey(key)) {
                    throw error("duplicate object key: " + key);
                }
                space();
                require(':');
                result.put(key, value(depth));
                space();
                if (take('}')) {
                    return result;
                }
                require(',');
            }
        }

        private List<Object> array(int depth) {
            position++;
            ArrayList<Object> result = new ArrayList<Object>();
            space();
            if (take(']')) {
                return result;
            }
            while (true) {
                result.add(value(depth));
                space();
                if (take(']')) {
                    return result;
                }
                require(',');
            }
        }

        private String string() {
            require('"');
            StringBuilder result = new StringBuilder();
            while (position < text.length()) {
                char character = text.charAt(position++);
                if (character == '"') {
                    return result.toString();
                }
                if (character < 0x20) {
                    throw error("unescaped control character");
                }
                if (character != '\\') {
                    result.append(character);
                    continue;
                }
                if (position >= text.length()) {
                    throw error("unfinished escape");
                }
                char escaped = text.charAt(position++);
                switch (escaped) {
                    case '"':
                    case '\\':
                    case '/':
                        result.append(escaped);
                        break;
                    case 'b':
                        result.append('\b');
                        break;
                    case 'f':
                        result.append('\f');
                        break;
                    case 'n':
                        result.append('\n');
                        break;
                    case 'r':
                        result.append('\r');
                        break;
                    case 't':
                        result.append('\t');
                        break;
                    case 'u':
                        if (position + 4 > text.length()) {
                            throw error("short unicode escape");
                        }
                        int code = 0;
                        for (int i = 0; i < 4; i++) {
                            int digit = Character.digit(text.charAt(position++), 16);
                            if (digit < 0) {
                                throw error("invalid unicode escape");
                            }
                            code = code * 16 + digit;
                        }
                        result.append((char) code);
                        break;
                    default:
                        throw error("invalid escape");
                }
            }
            throw error("unterminated string");
        }

        private Number number() {
            int start = position;
            if (take('-') && position >= text.length()) {
                throw error("unfinished number");
            }
            if (take('0')) {
                if (position < text.length() && Character.isDigit(text.charAt(position))) {
                    throw error("leading zero");
                }
            } else {
                digits(true);
            }
            boolean integral = true;
            if (take('.')) {
                integral = false;
                digits(true);
            }
            if (position < text.length()
                && (text.charAt(position) == 'e' || text.charAt(position) == 'E')) {
                integral = false;
                position++;
                if (position < text.length()
                    && (text.charAt(position) == '+' || text.charAt(position) == '-')) {
                    position++;
                }
                digits(true);
            }
            String token = text.substring(start, position);
            try {
                if (integral) {
                    return Long.valueOf(token);
                }
                Double value = Double.valueOf(token);
                if (value.isNaN() || value.isInfinite()) {
                    throw error("non-finite number");
                }
                return value;
            } catch (NumberFormatException failure) {
                throw error("invalid number");
            }
        }

        private void digits(boolean required) {
            int start = position;
            while (position < text.length() && Character.isDigit(text.charAt(position))) {
                position++;
            }
            if (required && start == position) {
                throw error("expected a digit");
            }
        }

        private void literal(String expected) {
            if (!text.regionMatches(position, expected, 0, expected.length())) {
                throw error("invalid literal");
            }
            position += expected.length();
        }

        private void space() {
            while (position < text.length()) {
                char character = text.charAt(position);
                if (character != ' ' && character != '\n' && character != '\r' && character != '\t') {
                    return;
                }
                position++;
            }
        }

        private boolean take(char expected) {
            if (position < text.length() && text.charAt(position) == expected) {
                position++;
                return true;
            }
            return false;
        }

        private void require(char expected) {
            if (!take(expected)) {
                throw error("expected '" + expected + "'");
            }
        }

        IllegalArgumentException error(String message) {
            return new IllegalArgumentException("JSON at " + position + ": " + message);
        }
    }
}
