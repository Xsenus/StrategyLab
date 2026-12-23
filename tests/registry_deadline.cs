// Executed only in the temporary copy built by test_registry_deadline.py.
if (args is ["probe"])
{
    foreach (var busyPool in new[] { false, true })
    foreach (var phase in new[] { "history", "result" })
    {
        using var listener = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0);
        listener.Start();
        var settings = new NpgsqlConnectionStringBuilder
        {
            Host = "127.0.0.1",
            Port = ((System.Net.IPEndPoint)listener.LocalEndpoint).Port,
            Database = "synthetic", Username = "synthetic", Password = "synthetic",
            Timeout = 20, SslMode = SslMode.Prefer, MaxPoolSize = 1
        };
        await using var pool = NpgsqlDataSource.Create(settings.ConnectionString);
        // Either another caller occupies the only slot, or the operation opens it itself.
        var pending = busyPool ? pool.OpenConnectionAsync().AsTask() : null;
        var store = new Registry(pool, new QueueGate("synthetic"));
        var job = new Work(Guid.NewGuid(), Guid.NewGuid(), "{}", new string('d', 64));
        using var stop = new CancellationTokenSource();
        Task operation = phase == "history"
            ? store.Previous(new Storage("."), "2020-01-02", stop.Token)
            : store.Complete(job, new string('a', 64), new string('b', 64), 1, stop.Token);
        using var peer = await listener.AcceptTcpClientAsync().WaitAsync(TimeSpan.FromSeconds(5));
        // Withhold the first server response until cancellation has been observed.
        var bytes = await peer.GetStream().ReadAsync(new byte[256]).AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        if (bytes == 0 || operation.IsCompleted || pending?.IsCompleted is true)
            throw new Exception("Expected pending connection");
        stop.Cancel();
        try
        {
            await operation.WaitAsync(TimeSpan.FromSeconds(5));
            throw new Exception("Operation completed despite cancellation");
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested)
        {
            Console.WriteLine(phase + (busyPool ? " pool" : " handshake") + " cancelled");
        }
        listener.Stop();
        peer.Close();
        if (pending != null)
        {
            try
            {
                await using var unexpected = await pending.WaitAsync(TimeSpan.FromSeconds(5));
                throw new Exception("Unexpected server");
            }
            catch (NpgsqlException) { }
        }
    }
    return;
}
