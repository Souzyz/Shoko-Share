// Thin stdio entry. Python contains the current implementation in the checkout.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal static class ShokoBrowserHost
{
    private static async Task Pump(Stream source, Stream destination)
    {
        byte[] buffer = new byte[65536];
        int count;
        while ((count = await source.ReadAsync(buffer, 0, buffer.Length)) != 0) {
            await destination.WriteAsync(buffer, 0, count);
            await destination.FlushAsync();
        }
    }
    private static int Main(string[] args)
    {
        try {
            var config = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(
                File.ReadAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "host-runtime.json")));
            string origin = "chrome-extension://" + (string)config["extension_id"] + "/";
            if (args.Length < 1 || args[0] != origin) return 2;
            string repo = Path.GetFullPath((string)config["repo"]);
            var info = new ProcessStartInfo(Path.Combine(repo, @".venv\Scripts\python.exe"),
                "-B -m asuna.hands.personal_browser.native_host " + origin);
            info.WorkingDirectory = repo;
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.RedirectStandardInput = true;
            info.RedirectStandardOutput = true;
            info.RedirectStandardError = true;
            using (var child = Process.Start(info)) {
                var input = Pump(Console.OpenStandardInput(), child.StandardInput.BaseStream);
                var output = Pump(child.StandardOutput.BaseStream, Console.OpenStandardOutput());
                child.StandardError.BaseStream.CopyToAsync(Stream.Null);
                Task.WaitAny(input, output);
                child.StandardInput.Close();
                if (!child.WaitForExit(2000)) child.Kill();
                output.Wait(2000);
                return 0;
            }
        } catch { return 1; }
    }
}
