using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

internal static class StdioLauncher
{
    private static string Quote(string value)
    {
        return "\"" + Regex.Replace(value, "(\\\\*)(\"|$)", match =>
        {
            string slashes = match.Groups[1].Value;
            return match.Groups[2].Value == "\"" ? slashes + slashes + "\\\"" : slashes + slashes;
        }) + "\"";
    }

    private static void Copy(Stream source, Stream target)
    {
        byte[] buffer = new byte[8192];
        int length;
        while ((length = source.Read(buffer, 0, buffer.Length)) != 0)
        {
            target.Write(buffer, 0, length);
            target.Flush();
        }
    }

    private static int Main(string[] args)
    {
        try
        {
            string python = Environment.GetEnvironmentVariable("BLUEBELL_CODEX_STDIO_PYTHON");
            string script = Environment.GetEnvironmentVariable("BLUEBELL_CODEX_STDIO_SCRIPT");
            var start = new ProcessStartInfo(python,
                "-X utf8 -u " + Quote(script) + " " + string.Join(" ", args.Select(Quote)));
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.RedirectStandardInput = true;
            start.RedirectStandardOutput = true;
            start.RedirectStandardError = true;
            using (Process child = Process.Start(start))
            {
                Task.Run(() =>
                {
                    using (Stream input = child.StandardInput.BaseStream)
                    {
                        try { Copy(Console.OpenStandardInput(), input); }
                        catch (IOException) { }
                    }
                });
                Task output = Task.Run(() => Copy(child.StandardOutput.BaseStream, Console.OpenStandardOutput()));
                Task error = Task.Run(() => Copy(child.StandardError.BaseStream, Console.OpenStandardError()));
                child.WaitForExit();
                Task.WaitAll(output, error);
                return child.ExitCode;
            }
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
    }
}
