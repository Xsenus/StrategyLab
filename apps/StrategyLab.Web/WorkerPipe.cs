using System.Diagnostics;

internal static class WorkerPipe
{
    // A worker can stop reading before a request fits in the OS pipe. Keep
    // the deadline and lease live even when the pipe itself cannot cancel.
    // The caller owns the process and kills the tree on every early return.
    internal static async Task<bool> Wait(Task operation, Func<CancellationToken, Task<bool>> pulse, CancellationToken token)
    {
        while (!operation.IsCompleted)
        {
            await Task.WhenAny(operation, Task.Delay(500, token));
            token.ThrowIfCancellationRequested();
            if (!operation.IsCompleted && !await CheckLease(pulse, token)) return false;
        }
        token.ThrowIfCancellationRequested();
        await operation;
        return true;
    }

    internal static Task<bool> CheckLease(Func<CancellationToken, Task<bool>> pulse, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        // Request SQL cancellation, but don't keep Python alive waiting for its acknowledgement.
        return pulse(token).WaitAsync(token);
    }

    internal static async Task<bool> Send(Process worker, string json)
    {
        try
        {
            await worker.StandardInput.WriteAsync(json);
            await worker.StandardInput.FlushAsync();
            worker.StandardInput.Close();
            return true;
        }
        catch (IOException)
        {
            // An early exit (e.g. failure to join the job) can break the pipe.
            // Check the exit status, but never accept a result on a short write.
            return false;
        }
    }
}

// Read the ASCII protocol as bytes. StreamReader.ReadLineAsync can buffer
// arbitrarily much data before a newline, outside the worker's memory budget.
internal sealed class WorkerOutput(Stream stream)
{
    internal sealed class InvalidReply : Exception { }

    readonly byte[] block = new byte[512];
    readonly byte[] line = new byte[65]; // SHA-256, optionally followed by CR
    int offset, available, count;
    internal int Progress { get; private set; } = 1;
    internal string? Digest { get; private set; }

    internal async Task<bool> ReadAsync(CancellationToken token)
    {
        int length = 0;
        while (true)
        {
            token.ThrowIfCancellationRequested();
            if (offset == available)
            {
                available = await stream.ReadAsync(block, token);
                offset = 0;
                if (available == 0)
                {
                    if (length != 0) throw new InvalidReply();
                    return false;
                }
            }
            if (Digest != null) throw new InvalidReply();
            var value = block[offset++];
            if (value == '\n')
            {
                if (length > 0 && line[length - 1] == '\r') length--;
                Accept(line.AsSpan(0, length));
                return true;
            }
            if (length == line.Length || (length == 64 && value != '\r')) throw new InvalidReply();
            line[length++] = value;
        }
    }

    void Accept(ReadOnlySpan<byte> record)
    {
        if (record.Length == 64 && !record.ContainsAnyExcept("0123456789abcdef"u8))
        {
            Digest = System.Text.Encoding.ASCII.GetString(record);
            return;
        }

        // At most 160 variants and a final progress update. Rounding can
        // produce equal consecutive values. A failed worker may send none.
        if (++count > 161 || record.Length is < 1 or > 2 || record[0] == '0' ||
            record.ContainsAnyExceptInRange((byte)'0', (byte)'9')) throw new InvalidReply();
        int n = record[0] - '0';
        if (record.Length == 2) n = 10 * n + record[1] - '0';
        if (n < Progress || n > 95) throw new InvalidReply();
        Progress = n;
    }
}
