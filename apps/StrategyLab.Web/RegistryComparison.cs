using System.Text.Json;

static class RegistryComparison
{
    // Match Snapshot's ordering of canonical UUIDs and lowercase hex fingerprints.
    // Keep every field, including unknown ones, so jsonb comparison can detect loss.
    public static string Ordered(JsonElement archive)
    {
        static string Key(JsonElement row, string field)
        {
            if (row.ValueKind != JsonValueKind.Object || !row.TryGetProperty(field, out var key)
                || key.ValueKind != JsonValueKind.String)
                throw new JsonException();
            return key.GetString()!;
        }

        static object Value(JsonProperty entry)
        {
            if (entry.Name is not ("jobs" or "results")) return entry.Value;
            if (entry.Value.ValueKind != JsonValueKind.Array) throw new JsonException();
            var field = entry.Name == "jobs" ? "id" : "fingerprint";
            return entry.Value.EnumerateArray().OrderBy(row => Key(row, field), StringComparer.Ordinal);
        }

        return JsonSerializer.Serialize(archive.EnumerateObject().ToDictionary(item => item.Name, Value));
    }
}
