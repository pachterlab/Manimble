using System.IO;
using System.Windows.Media.Imaging;

namespace Manimble;

public partial class MainWindow
{
    /// MANIMBLE_TEST_LATER=<slide with several builds> (the Mac's LaterBuildsTest.swift): moves its first text in build 1,
    /// applies that to the later builds, retypes the text, saves the first slide's dark-mode thumbnail, and opens
    /// MANIMBLE_TEST_LATER_DECK right after this deck, twice. later.log and thumb-dark.png in MANIMBLE_TEST_OUT.
    async Task LaterBuildsTest(string slide)
    {
        var dir = Environment.GetEnvironmentVariable("MANIMBLE_TEST_OUT") ?? Path.GetTempPath();
        Directory.CreateDirectory(dir);
        var log = Path.Combine(dir, "later.log");
        File.WriteAllText(log, "");
        void Log(string s) => File.AppendAllText(log, s + Environment.NewLine);
        async Task Settled()
        {
            await Task.Delay(300);
            while (queuedEdits > 0 || busy > 0 || openingDeck || scene?.Optimistic == true) await Task.Delay(100);
            await Task.Delay(700);
        }
        string Places(int oid) => string.Join(" ", (scene?.Stops ?? new()).Select(s => s.Box(oid) is { } b ? $"{b.X + b.Width / 2:0},{b.Y + b.Height / 2:0}" : "-"));
        try
        {
            for (int i = 0; i < 600 && (scene == null || !canvas.HasSlide); i++) await Task.Delay(100);
            await SelectScene(slide);
            await Settled();
            if (canvas.Stop?.Visible.Select(v => (int)v[0]).FirstOrDefault(i => scene?.Obj(i) is { Kind: "text", TextOk: true }, -1) is not (>= 0 and int oid)) { Log("no text"); return; }
            canvas.Select(new[] { oid });
            Log("places: " + Places(oid));
            OnMoveCommitted(new() { oid }, 60, 0);
            await Settled();
            Log($"moved: {Places(oid)} offered={OffersLater(oid)}");
            ApplyMoveToLaterBuilds();
            await Settled();
            Log($"applied to later builds: {Places(oid)} offered={OffersLater(oid)} | {StatusText.Text}");
            Submit(() => RunEdit(new() { ["oid"] = oid, ["op"] = "text", ["value"] = "Retyped on the slide" }));
            await Settled();
            Log($"retyped: {scene?.Obj(oid)?.Value} | {StatusText.Text}");
            var view = Images.View;
            Images.View = ColorView.Dark;
            if (Images.Load(state?.Scenes.FirstOrDefault()?.Thumb) is { } thumb)
            {
                var enc = new PngBitmapEncoder();
                enc.Frames.Add(BitmapFrame.Create(thumb));
                using var f = File.Create(Path.Combine(dir, "thumb-dark.png"));
                enc.Save(f);
            }
            Images.View = view;
            if (Environment.GetEnvironmentVariable("MANIMBLE_TEST_LATER_DECK") is { Length: > 0 } other && workspace?.Original is { } first)
            {
                workspace.Save();                        // (so no question about unsaved edits: run this on a copy)
                _ = OpenDeck(other); _ = OpenDeck(first); _ = OpenDeck(other);
                await Settled();
                Log($"opened other, first, other: {workspace?.ProjectName} slides={slides.Count} on screen={sceneName} slide={canvas.HasSlide}");
            }
        }
        catch (Exception ex) { Log("failed: " + ex); }
        finally { Log("done"); }
    }
}
