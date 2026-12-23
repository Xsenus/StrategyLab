// Executed only in the temporary copy built by test_registry_deadline.py.
if (args is ["probe"])
{
    using var listener = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0);
    listener.Start();
    var settings = new NpgsqlConnectionStringBuilder
    {
        Host = "127.0.0.1",
        Port = ((System.Net.IPEndPoint)listener.LocalEndpoint).Port,
        Database = "synthetic", Username = "synthetic", Password = "synthetic",
        Timeout = 20, SslMode = SslMode.Disable, MaxPoolSize = 1
    };
    await using var pool = NpgsqlDataSource.Create(settings.ConnectionString);
    // Keep the only slot busy. Neither registry operation can reach a database.
    var pending = pool.OpenConnectionAsync().AsTask();
    using var peer = await listener.AcceptTcpClientAsync().WaitAsync(TimeSpan.FromSeconds(5));
    var store = new Registry(pool, new QueueGate("synthetic"));
    var job = new Work(Guid.NewGuid(), Guid.NewGuid(), "{}", new string('d', 64));
    foreach (var phase in new[] { "history", "result" })
    {
        using var stop = new CancellationTokenSource();
        Task operation = phase == "history"
            ? store.Previous(new Storage("."), "2020-01-02", stop.Token)
            : store.Complete(job, new string('a', 64), new string('b', 64), 1, stop.Token);
        if (operation.IsCompleted || pending.IsCompleted) throw new Exception("Expected pool contention");
        stop.Cancel();
        try
        {
            await operation.WaitAsync(TimeSpan.FromSeconds(5));
            throw new Exception("Operation completed despite cancellation");
        }
        catch (OperationCanceledException) when (stop.IsCancellationRequested)
        {
            Console.WriteLine(phase + " cancelled");
        }
    }
    listener.Stop();
    peer.Close();
    try { await using var unexpected = await pending.WaitAsync(TimeSpan.FromSeconds(5)); throw new Exception("Unexpected server"); }
    catch (NpgsqlException) { }
    return;
}
