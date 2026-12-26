// Compiled by test_worker_reply.py with the actual pipe reader and classifier.
using System.Text;

string digest = new('a', 64);
string progress = string.Concat(Enumerable.Range(1, 160).Select(i => (3 + 85 * i / 160) + "\r\n")) + "95\r\n";
using var stop = new CancellationTokenSource(TimeSpan.FromSeconds(10));

async Task Read(string text, int fragment, bool valid, int updates = 0)
{
    using var stream = new Chunks(Encoding.UTF8.GetBytes(text), fragment);
    var output = new WorkerOutput(stream);
    int seen = 0;
    try
    {
        while (await output.ReadAsync(stop.Token))
            if (output.Digest == null) seen++;
        if (!valid || output.Digest != digest || seen != updates || (updates > 0 && output.Progress != 95))
            throw new Exception($"Unexpected parsed output ({fragment}, {seen}, {valid})");
    }
    catch (WorkerOutput.InvalidReply) when (!valid) { }
}

foreach (int fragment in new[] { 1, 2, 63, 64, 65, 66, 512 })
{
    await Read(digest + "\n", fragment, true);
    await Read("1\n95\n" + digest + "\n", fragment, true, 2);
    await Read(progress + digest + "\r\n", fragment, true, 161);
    foreach (string invalid in new[] {
        "\n", "0\n", "03\n", "-1\n", "+1\n", " 3\n", "3 \n", "96\n", "100\n", "10\n9\n", "3\r9\n",
        "9\r\r\n", "8\0\n", "\uFEFF1\n", "é\n", "1\n" + progress, digest.ToUpperInvariant() + "\n",
        digest[..63] + "\n", digest + "a\n", digest + "\n", digest + "\n1\n"
    })
        await Read(invalid + digest + "\n", fragment, false);
    await Read(digest, fragment, false);
    await Read(digest + "\r", fragment, false);
    await Read(digest + "\nX", fragment, false);
}

using (var cancelled = new CancellationTokenSource())
{
    using var stream = new Chunks("5\n6\n"u8.ToArray(), 512);
    var output = new WorkerOutput(stream);
    if (!await output.ReadAsync(stop.Token)) throw new Exception();
    cancelled.Cancel();
    try { await output.ReadAsync(cancelled.Token); throw new Exception("Ignored cancellation"); }
    catch (OperationCanceledException) { }
}

async Task CheckTail(string text, string expected)
{
    using var source = new StreamReader(new Chunks(Encoding.UTF8.GetBytes(text), 37));
    var tail = await WorkerError.ReadTail(source, stop.Token);
    if (tail.Length > 65 || WorkerError.Classify(3, tail) != expected)
        throw new Exception($"Unexpected diagnostic at length {text.Length}");
}
foreach (int n in new[] { 0, 4095, 4096, 4097, 8191, 8192, 8193, 1048576 })
    await CheckTail(new string('x', n) + "\r\nDISK_LIMIT\r\n", "DISK_LIMIT");
await CheckTail(new string('x', 4096) + "DISK_BUSY" + new string(' ', 4096), "CALCULATION");
await CheckTail(new string('x', 4095) + "\nDISK_BUSY" + new string(' ', 4096), "DISK_BUSY");
await CheckTail(new string('x', 8192) + "\nAUDIT_BAD\n", "AUDIT_FAILED");
foreach (int n in new[] { 4095, 4096, 4097, 8191, 8192, 8193, 12288, 1048576 })
{
    string blanks = new(' ', n);
    string lines = new('\n', n);
    await CheckTail("DISK_LIMIT\n" + lines, "DISK_LIMIT");
    await CheckTail("DISK_LIMIT\n" + blanks, "DISK_LIMIT");
    await CheckTail(blanks + "DISK_LIMIT" + blanks, "DISK_LIMIT");
    await CheckTail("DISK_LIMIT" + blanks + "x", "CALCULATION");
    await CheckTail("DISK_LIMIT\r" + lines + "warning" + blanks, "CALCULATION");
    await CheckTail("DISK_LIMIT\n" + blanks + "DISK_BUSY\r\n" + lines, "DISK_BUSY");
    await CheckTail("DISK_LIMIT\n" + new string('x', n) + "DISK_BUSY", "CALCULATION");
    await CheckTail("DIGEST_MISMATCH " + new string('x', n) + lines, "DATA_CHANGED");
    await CheckTail("AUDIT_" + new string('x', n) + lines, "AUDIT_FAILED");
}
await CheckTail("DISK_LIMIT\r\n" + new string('\u2003', 12288) + "\t\r\n", "DISK_LIMIT");
await CheckTail("DISK_LIMIT\t" + new string('\t', 8192) + "DISK_BUSY", "CALCULATION");
await CheckTail(new string('\n', 12288), "CALCULATION");
Console.WriteLine("OK");

sealed class Chunks(byte[] data, int length) : MemoryStream(data)
{
    public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken token = default)
        => base.ReadAsync(buffer[..Math.Min(length, buffer.Length)], token);
}
