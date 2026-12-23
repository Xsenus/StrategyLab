using System.Diagnostics;

internal static class WorkerPipe
{
    // A worker can stop reading before a request fits in the OS pipe. Keep
    // the deadline and lease live even when the pipe itself cannot cancel.
    // The caller owns the process and kills the tree on every early return.
    internal static async Task<bool> Wait(Task operation, Func<Task<bool>> pulse, CancellationToken token)
    {
        while (!operation.IsCompleted)
        {
            await Task.WhenAny(operation, Task.Delay(500, token));
            token.ThrowIfCancellationRequested();
            if (!operation.IsCompleted && !await pulse()) return false;
        }
        token.ThrowIfCancellationRequested();
        await operation;
        return true;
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
