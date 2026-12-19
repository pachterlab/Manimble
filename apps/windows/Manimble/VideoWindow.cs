using System.Globalization;
using System.IO;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Effects;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Win32;

namespace Manimble;

/// The video's length as a bar with its pauses marked: click or drag to go to a time, click a mark to go to that pause.
public sealed class VideoTimeline : FrameworkElement
{
    const double Inset = 8;
    static readonly Brush Track = new SolidColorBrush(Color.FromArgb(0x50, 0x80, 0x80, 0x80));
    static readonly Brush Mark = new SolidColorBrush(Color.FromRgb(0xFF, 0x95, 0x00));
    static readonly Pen KnobEdge = new(new SolidColorBrush(Color.FromArgb(0x80, 0x80, 0x80, 0x80)), 1);

    public double Duration = 1;
    public double Time;
    public IReadOnlyList<double> Marks = Array.Empty<double>();
    public event Action<double>? Seek;

    public VideoTimeline() { Height = 26; }

    double X(double t) => Inset + Math.Max(ActualWidth - 2 * Inset, 0) * Math.Clamp(t / Math.Max(Duration, 0.001), 0, 1);

    protected override void OnRender(DrawingContext dc)
    {
        dc.DrawRectangle(Brushes.Transparent, null, new Rect(RenderSize));      // clicks beside the bar count
        double mid = ActualHeight / 2;
        void Bar(double from, double to, Brush b) => dc.DrawRoundedRectangle(b, null, new Rect(from, mid - 2, Math.Max(to - from, 0), 4), 2, 2);
        Bar(Inset, Math.Max(ActualWidth - Inset, Inset), Track);
        Bar(Inset, X(Time), (Brush)Application.Current.Resources["SelectionBrush"]);
        foreach (var m in Marks) dc.DrawRoundedRectangle(Mark, null, new Rect(X(m) - 2, mid - 9, 4, 18), 2, 2);
        dc.DrawEllipse(Brushes.White, KnobEdge, new Point(X(Time), mid), 6, 6);
    }

    void Go(double x, bool snap)
    {
        if (snap && Marks.Count > 0)
        {
            var m = Marks.MinBy(t => Math.Abs(X(t) - x));
            if (Math.Abs(X(m) - x) < 5) { Seek?.Invoke(m); return; }
        }
        Seek?.Invoke(Math.Clamp((x - Inset) / Math.Max(ActualWidth - 2 * Inset, 1), 0, 1) * Duration);
    }

    protected override void OnMouseLeftButtonDown(MouseButtonEventArgs e) { CaptureMouse(); Go(e.GetPosition(this).X, snap: true); e.Handled = true; }
    protected override void OnMouseMove(MouseEventArgs e) { if (IsMouseCaptured) Go(e.GetPosition(this).X, snap: false); }
    protected override void OnMouseLeftButtonUp(MouseButtonEventArgs e) => ReleaseMouseCapture();
}

/// Insert > Video… and Edit Pauses… (the Mac's VideoSheet.swift): watch the video, stop it where the slide should
/// pause, and type the text that comes up there. Playing it here stops at every pause with its text, as the show does.
public sealed class VideoWindow : Window
{
    sealed class Row
    {
        public int? Id;                  // its place among the pauses the slide already has
        public double Time;
        public TextBlock? Prompt;        // over the empty box
        public readonly TextBox Field = new() { VerticalAlignment = VerticalAlignment.Center, Padding = new Thickness(4, 3, 4, 3) };
    }

    const double Gap = 0.05;             // seconds between two pauses, as in the engine (video.MIN_GAP)

    readonly MediaElement media = new()
    {
        LoadedBehavior = MediaState.Manual, UnloadedBehavior = MediaState.Close, Stretch = Stretch.Uniform, ScrubbingEnabled = true,
    };
    readonly TextBlock caption = new()
    {
        FontSize = 20, FontWeight = FontWeights.Medium, Foreground = Brushes.White, TextAlignment = TextAlignment.Center,
        TextWrapping = TextWrapping.Wrap, VerticalAlignment = VerticalAlignment.Bottom, Margin = new Thickness(24, 0, 24, 16),
        IsHitTestVisible = false, Effect = new DropShadowEffect { Color = Colors.Black, BlurRadius = 6, ShadowDepth = 0, Opacity = 1 },
    };
    readonly VideoTimeline timeline = new();
    readonly TextBlock clock = new() { FontSize = 12.5, Opacity = 0.7, VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(8, 0, 0, 0) };
    readonly StackPanel list = new() { Margin = new Thickness(8, 8, 8, 2) };
    readonly TextBlock playGlyph = Glyph(PlayIcon);
    readonly CheckBox soundBox = new() { Content = "Play its sound", VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 0, 12, 0) };
    readonly DispatcherTimer timer = new(DispatcherPriority.Render) { Interval = TimeSpan.FromMilliseconds(15) };
    readonly List<Row> rows = new();
    readonly double duration;
    readonly bool hasSound;
    readonly double turn;                // degrees clockwise the file says to turn its picture
    readonly bool wide;                  // wider than high once turned
    double time;
    bool playing;
    DateTime lastTick;

    const string PlayIcon = "", PauseIcon = "";

    /// The engine's list for `insert_video` and `video_pauses`, set when Insert or Apply was pressed (null: cancelled).
    public JsonArray? Pauses { get; private set; }
    /// Whether its sound plays; null when the file has none.
    public bool? Sound => hasSound ? soundBox.IsChecked == true : null;
    /// Windows could not play the file.
    public bool Failed { get; private set; }
    public bool Ready { get; private set; }

    public VideoWindow(Window owner, string path, VideoFileInfo info, IEnumerable<VideoPause> pauses, bool sound, bool editing)
    {
        Owner = owner;
        Title = editing ? "Edit video pauses" : "Insert video";
        Width = 780; Height = 740; MinWidth = 520; MinHeight = 480;
        WindowStartupLocation = WindowStartupLocation.CenterOwner;
        ShowInTaskbar = false;
        duration = info.Duration;
        hasSound = info.Sound;
        turn = info.Rotation;
        wide = info.Aspect > 1;

        var screen = new Grid { Background = Brushes.Black, ClipToBounds = true };
        screen.Children.Add(media); screen.Children.Add(caption);

        timeline.Duration = duration;
        timeline.Margin = new Thickness(0, 10, 0, 6);
        timeline.Seek += t => { Stop(); GoTo(t); };

        soundBox.IsEnabled = hasSound;
        soundBox.IsChecked = hasSound && sound;
        soundBox.ToolTip = hasSound ? "Off: the slide plays the video silently" : "This video has no sound";
        ToolTipService.SetShowOnDisabled(soundBox, true);
        soundBox.Click += (_, _) => media.IsMuted = soundBox.IsChecked != true;
        media.IsMuted = true;                            // until the first frame is up (OnOpened)

        var add = new Button
        {
            Content = "+ Pause Here", Padding = new Thickness(10, 3, 10, 3),
            ToolTip = "The slide waits for a click at the time shown, and text can come up there",
        };
        add.Click += (_, _) => AddPause();
        var left = new StackPanel { Orientation = Orientation.Horizontal };
        left.Children.Add(IconButton(playGlyph, "Play or stop (Space)", TogglePlay));
        left.Children.Add(IconButton(Glyph(""), "Back a little", () => { Stop(); GoTo(time - 0.1); }));
        left.Children.Add(IconButton(Glyph(""), "Forward a little", () => { Stop(); GoTo(time + 0.1); }));
        left.Children.Add(clock);
        var controls = new DockPanel { LastChildFill = false, Margin = new Thickness(0, 0, 0, 10) };
        DockPanel.SetDock(add, Dock.Right); DockPanel.SetDock(soundBox, Dock.Right);
        controls.Children.Add(add); controls.Children.Add(soundBox); controls.Children.Add(left);

        var scroll = new ScrollViewer { Content = list, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
        var listBox = new Border
        {
            Child = scroll, Height = 150, BorderThickness = new Thickness(1), BorderBrush = new SolidColorBrush(Color.FromArgb(0x40, 0x80, 0x80, 0x80)),
        };

        var cancel = new Button { Content = "Cancel", IsCancel = true, MinWidth = 80, Margin = new Thickness(8, 0, 8, 0), Padding = new Thickness(10, 3, 10, 3) };
        var ok = new Button { Content = editing ? "Apply" : "Insert", MinWidth = 80, Padding = new Thickness(10, 3, 10, 3), ToolTip = "Ctrl+Enter" };
        ok.Click += (_, _) => Commit();
        var hint = new TextBlock
        {
            Text = $"{Path.GetFileName(path)}  ·  each pause is a build of the slide", FontSize = 11.5, Opacity = 0.7,
            VerticalAlignment = VerticalAlignment.Center, TextTrimming = TextTrimming.CharacterEllipsis,
        };
        var foot = new DockPanel { Margin = new Thickness(0, 12, 0, 0) };
        DockPanel.SetDock(ok, Dock.Right); DockPanel.SetDock(cancel, Dock.Right);
        foot.Children.Add(ok); foot.Children.Add(cancel); foot.Children.Add(hint);

        var root = new DockPanel { Margin = new Thickness(16) };
        foreach (var v in new FrameworkElement[] { foot, listBox, controls, timeline }) { DockPanel.SetDock(v, Dock.Bottom); root.Children.Add(v); }
        root.Children.Add(screen);
        Content = root;

        foreach (var p in pauses) rows.Add(NewRow(rows.Count, p.Time, p.Text));
        LayoutRows();

        media.MediaOpened += OnOpened;
        media.MediaEnded += (_, _) => { if (playing) { Stop(); GoTo(duration); } };
        media.MediaFailed += (_, e) => { Log.Note("video: " + e.ErrorException?.Message); Failed = true; Close(); };
        timer.Tick += (_, _) => Tick();
        PreviewKeyDown += OnKey;
        Loaded += (_, _) => { media.Source = new Uri(path); media.Play(); media.Pause(); };       // loads it, showing the first frame
        Closed += (_, _) => { timer.Stop(); media.Close(); };
        Refresh();
    }

    void OnOpened(object? sender, RoutedEventArgs e)
    {
        if (!media.HasVideo) { Failed = true; Close(); return; }
        // a phone held upright: the file says by how much to turn the picture, which WPF may not have done
        if (turn % 180 != 0 && media.NaturalVideoWidth > media.NaturalVideoHeight != wide) media.LayoutTransform = new RotateTransform(turn);
        media.Pause();
        media.IsMuted = soundBox.IsChecked != true;
        Ready = true;
        GoTo(time);
    }

    void OnKey(object sender, KeyEventArgs e)
    {
        if (e.Key == Key.Enter && Keyboard.Modifiers.HasFlag(ModifierKeys.Control)) { Commit(); e.Handled = true; }
        else if (e.Key == Key.Space && Keyboard.Modifiers == ModifierKeys.None && Keyboard.FocusedElement is not TextBox) { TogglePlay(); e.Handled = true; }
    }

    static TextBlock Glyph(string s) => new() { Text = s, FontFamily = new FontFamily("Segoe Fluent Icons, Segoe MDL2 Assets"), FontSize = 13 };

    static Button IconButton(TextBlock glyph, string tip, Action a)
    {
        var b = new Button { Content = glyph, ToolTip = tip, Padding = new Thickness(9, 5, 9, 5), Margin = new Thickness(0, 0, 6, 0), VerticalAlignment = VerticalAlignment.Center };
        System.Windows.Automation.AutomationProperties.SetName(b, tip);
        b.Click += (_, _) => a();
        return b;
    }

    public static string Label(double t)
    {
        var h = (int)Math.Round(t * 100, MidpointRounding.AwayFromZero);
        return $"{h / 6000}:{h / 100 % 60:00}.{h % 100:00}";
    }

    // ---------------------------------------------------------------- playing

    void Tick()
    {
        if (!playing) return;
        var t = media.Position.TotalSeconds;
        // right after a seek WPF can still report the old position: skip a reading the video cannot have reached yet
        if (t > time + (DateTime.UtcNow - lastTick).TotalSeconds + 0.5) return;
        lastTick = DateTime.UtcNow;
        // stop at a pause that has just been passed, as the show does
        if (rows.FirstOrDefault(r => r.Time > time + 0.001 && r.Time <= t) is { } hit) { Stop(); GoTo(hit.Time); return; }
        time = Math.Clamp(Math.Max(t, time), 0, duration);
        Refresh();
    }

    void Stop()
    {
        if (!playing) return;
        playing = false;
        timer.Stop();
        media.Pause();
    }

    void GoTo(double t)
    {
        time = Math.Clamp(t, 0, duration);
        // at the very end there is no picture to show: the last frame is a moment before it
        media.Position = TimeSpan.FromSeconds(Math.Min(time, Math.Max(duration - 0.02, 0)));
        Refresh();
    }

    void Refresh()
    {
        timeline.Time = time;
        timeline.InvalidateVisual();
        clock.Text = Label(time) + " / " + Label(duration);
        playGlyph.Text = playing ? PauseIcon : PlayIcon;
        caption.Text = playing ? "" : rows.FirstOrDefault(r => Math.Abs(r.Time - time) < 0.02)?.Field.Text ?? "";
    }

    void TogglePlay()
    {
        if (!Ready) return;
        if (playing) { var t = time; Stop(); GoTo(t); return; }
        if (time >= duration - 0.05) GoTo(0);
        lastTick = DateTime.UtcNow;
        playing = true;
        media.Play();
        timer.Start();
        Refresh();
    }

    // ---------------------------------------------------------------- pauses

    Row NewRow(int? id, double t, string text)
    {
        var r = new Row { Id = id, Time = t };
        r.Field.Text = text;
        r.Field.TextChanged += (_, _) =>
        {
            if (r.Prompt != null) r.Prompt.Visibility = r.Field.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
            if (Math.Abs(time - r.Time) > 0.001) { Stop(); GoTo(r.Time); }      // the caption shows on its frame as it is typed
            else Refresh();
        };
        return r;
    }

    void LayoutRows()
    {
        rows.Sort((a, b) => a.Time.CompareTo(b.Time));
        foreach (var old in list.Children.OfType<DockPanel>())
            foreach (var g in old.Children.OfType<Grid>()) g.Children.Clear();       // frees the text boxes for their new rows
        list.Children.Clear();
        if (rows.Count == 0)
            list.Children.Add(new TextBlock
            {
                Text = "No pauses yet. Play the video or drag along the bar, then click Pause Here where the slide should wait for a click.",
                TextWrapping = TextWrapping.Wrap, Opacity = 0.7,
            });
        foreach (var r in rows)
        {
            var at = new Button { Content = Label(r.Time), ToolTip = "Show this pause", Width = 84, Margin = new Thickness(0, 0, 8, 0), Padding = new Thickness(4, 3, 4, 3) };
            at.Click += (_, _) => { Stop(); GoTo(r.Time); };
            var prompt = new TextBlock
            {
                Text = "Text to show here (optional)", Opacity = 0.5, IsHitTestVisible = false, Margin = new Thickness(8, 0, 0, 0),
                VerticalAlignment = VerticalAlignment.Center, Visibility = r.Field.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed,
            };
            r.Prompt = prompt;
            var field = new Grid();
            field.Children.Add(r.Field); field.Children.Add(prompt);
            System.Windows.Automation.AutomationProperties.SetName(r.Field, $"Text to show at {Label(r.Time)}");
            var move = IconButton(Glyph(""), "Move this pause to the time shown in the player", () => MovePause(r));
            var remove = IconButton(Glyph(""), "Remove this pause and its text", () => { rows.Remove(r); LayoutRows(); });
            move.Margin = new Thickness(8, 0, 6, 0); remove.Margin = new Thickness(0);
            var row = new DockPanel { Margin = new Thickness(0, 0, 0, 6) };
            DockPanel.SetDock(at, Dock.Left); DockPanel.SetDock(remove, Dock.Right); DockPanel.SetDock(move, Dock.Right);
            row.Children.Add(at); row.Children.Add(remove); row.Children.Add(move); row.Children.Add(field);
            list.Children.Add(row);
        }
        timeline.Marks = rows.Select(r => r.Time).ToList();
        Refresh();
    }

    /// Whether a pause can be at `t`: not at the ends of the video, nor on another pause.
    bool Free(double t, Row? except = null) =>
        t >= Gap && t <= duration - Gap && !rows.Any(r => r != except && Math.Abs(r.Time - t) < Gap);

    void AddPause()
    {
        Stop();
        var at = Math.Round(time, 3);
        if (rows.FirstOrDefault(r => Math.Abs(r.Time - at) < Gap) is { } there) { there.Field.Focus(); return; }
        if (!Free(at)) { System.Media.SystemSounds.Beep.Play(); return; }
        var row = NewRow(null, at, "");
        rows.Add(row);
        LayoutRows();
        GoTo(at);
        UpdateLayout();
        row.Field.Focus();
        row.Field.BringIntoView();
    }

    void MovePause(Row r)
    {
        Stop();
        var at = Math.Round(time, 3);
        if (!Free(at, r)) { System.Media.SystemSounds.Beep.Play(); return; }
        r.Time = at;
        LayoutRows();
        // moved past another pause the slide has: to the engine it is a new one, and the old one goes
        var ids = rows.Where(x => x.Id != null).Select(x => x.Id!.Value).ToList();
        if (!ids.SequenceEqual(ids.Order())) r.Id = null;
    }

    public void Commit()
    {
        Pauses = new JsonArray(rows.Select(r =>
        {
            var p = new JsonObject { ["time"] = r.Time, ["text"] = r.Field.Text };
            if (r.Id is int i) p["id"] = i;
            return (JsonNode)p;
        }).ToArray());
        Close();
    }

    // ---------------------------------------------------------------- for the headless test

    /// A pause at `t` saying `text`, made as the buttons make it.
    public void TestPause(double t, string text)
    {
        GoTo(t); AddPause();
        if (rows.FirstOrDefault(r => Math.Abs(r.Time - t) < 0.01) is { } row) row.Field.Text = text;
    }

    /// Plays from the start: where it stops by itself.
    public async Task<string> TestPlay()
    {
        GoTo(0); TogglePlay();
        for (int i = 0; i < 60 && playing; i++) await Task.Delay(100);
        return FormattableString.Invariant($"stopped at {time:0.00}, player at {media.Position.TotalSeconds:0.00}, caption “{caption.Text}”");
    }

    public string TestState => string.Join(" | ", rows.Select(r => FormattableString.Invariant($"{r.Id?.ToString(CultureInfo.InvariantCulture) ?? "new"}@{r.Time} {r.Field.Text}")));
}

public partial class MainWindow
{
    VideoWindow? videoWindow;

    async void InsertVideo_Click(object sender, RoutedEventArgs e)
    {
        if (sceneName == null || workspace == null) { Toast("Open a deck and pick a slide first", error: true); return; }
        var dlg = new OpenFileDialog { Title = "Choose a video to insert", Filter = "Videos|*.mp4;*.mov;*.m4v;*.avi;*.wmv;*.mkv;*.webm|All files|*.*" };
        if (dlg.ShowDialog(this) == true) await OpenVideoWindow(dlg.FileName);
    }

    /// The window on a video; null when it was cancelled or the video cannot be played (`failed` says what that means here).
    async Task<VideoWindow?> AskPauses(string path, IEnumerable<VideoPause> pauses, bool sound, bool editing, Action<string?> failed)
    {
        if (videoWindow != null) return null;
        VideoFileInfo? info = null; string? error = null;
        try { info = await engine.Call<VideoFileInfo>("video_info", new JsonObject { ["path"] = path }); }
        catch (Exception e) { error = e.Message; }
        if (info?.Ok != true) { failed(info?.Error ?? error); return null; }
        if (videoWindow != null) return null;
        var w = videoWindow = new VideoWindow(this, path, info, pauses, sound, editing);
        try { w.ShowDialog(); } finally { videoWindow = null; }
        if (w.Failed) { failed(null); return null; }
        return w.Pauses == null ? null : w;
    }

    /// The window for a new video; Insert copies the file into the deck folder and writes it into the slide.
    async Task OpenVideoWindow(string path)
    {
        var file = Path.GetFileName(path);
        var w = await AskPauses(path, Array.Empty<VideoPause>(), sound: true, editing: false, failed: why =>
            MessageBox.Show(this, why ?? $"Windows can't play {file}. Convert it to an MP4 (H.264) file first.", "This video can't be opened",
                            MessageBoxButton.OK, MessageBoxImage.Warning));
        if (w?.Pauses is not { } pauses || workspace is not { } ws || sceneName is not { } name) return;
        var stop = stopIndex;
        var sound = w.Sound ?? true;
        Submit(async () =>
        {
            Busy(+1, "Adding the video…");
            string? dest = null;
            EditResult? r = null; string? failure = null;
            try
            {
                // a copy in the deck folder, under a name not taken yet
                string stem = Path.GetFileNameWithoutExtension(path), ext = Path.GetExtension(path), to = Path.Combine(ws.Work, file);
                for (int n = 1; File.Exists(to); n++) to = Path.Combine(ws.Work, $"{stem}_{n}{ext}");
                dest = to;
                await Task.Run(() => File.Copy(path, to));
                r = await engine.Call<EditResult>("insert_video", new JsonObject
                {
                    ["scene"] = name, ["stop"] = stop, ["file"] = Path.GetFileName(to), ["pauses"] = pauses, ["sound"] = sound,
                });
            }
            catch (Exception e) { failure = e.Message; }
            Busy(-1);
            if (r?.Ok != true)
            {
                try { if (dest != null) File.Delete(dest); } catch (Exception e) { Log.Note("video: " + e.Message); }
                Toast(failure ?? r?.Error ?? "could not insert the video", error: true);
                return;
            }
            await ShowVideoEdit(r, name);
            if (sceneName == name && scene?.Objects != null)
            {
                var value = Path.GetFileName(dest);
                var mine = scene.Objects.Where(kv => kv.Value.Kind == "video" && kv.Value.Value == value && int.TryParse(kv.Key, out _)).Select(kv => int.Parse(kv.Key)).ToList();
                if (mine.Count > 0) canvas.Select(new[] { mine.Max() });
            }
            Toast("Inserted the video · Ctrl+Z to undo");
        });
    }

    async Task ShowVideoEdit(EditResult r, string name)
    {
        if (sceneName == name)
        {
            if (r.Stop is int s) stopIndex = s;
            await LoadScene(name, keepStop: true);
        }
        await ReloadState();
    }

    void EditVideoPauses_Click(object sender, RoutedEventArgs e) { if (Single is int s) EditVideoPauses(s); }

    async void EditVideoPauses(int oid)
    {
        if (scene?.Obj(oid)?.Video is not { Path: { } path } v || sceneName is not { } name) return;
        if (v.Pauses == null) { Toast("This video's parts are written by hand: change its play_to() calls in the source", error: true); return; }
        var seen = Seen;                                  // the render `oid` was picked in
        var w = await AskPauses(path, v.Pauses, v.Sound ?? true, editing: true, failed: why =>
            Toast(why ?? "Windows can't play this video, so its pauses can only be changed in the source", error: true));
        if (w?.Pauses is not { } pauses || sceneName != name) return;
        var req = new JsonObject { ["scene"] = name, ["oid"] = oid, ["stop"] = stopIndex, ["pauses"] = pauses };
        if (w.Sound is bool on) req["sound"] = on;
        if (seen != null) req["seen"] = seen;
        Submit(async () =>
        {
            Busy(+1, "Rendering…");
            EditResult? r = null; string? failure = null;
            try { r = await engine.Call<EditResult>("video_pauses", req); } catch (Exception e) { failure = e.Message; }
            Busy(-1);
            if (r?.Ok != true) { Toast(failure ?? r?.Error ?? "could not change the pauses", error: true); return; }
            if (r.Message == "no change") { Toast("No change"); return; }
            await ShowVideoEdit(r, name);
            Toast("Changed the video · Ctrl+Z to undo");
        });
    }

    /// The inspector's rows for a video.
    void ShowVideoFields(ObjInfo? o)
    {
        VideoFields.Visibility = o?.Kind == "video" ? Visibility.Visible : Visibility.Collapsed;
        if (o?.Kind != "video") return;
        var v = o.Video;
        VideoFile.Text = o.Value + (v?.Duration is double d ? "  ·  " + VideoWindow.Label(d) : "");
        EditPausesButton.IsEnabled = v?.Pauses != null;
        VideoNote.Text = v?.Pauses?.Count switch
        {
            null => "Its parts are written by hand; change its play_to() calls in the source.",
            0 => "Plays through without pausing.",
            int n => $"Pauses {n} time{(n == 1 ? "" : "s")}; each pause is a build.",
        } + v?.Sound switch { true => " Its sound plays.", false => " Its sound is off.", null => " It has no sound." };
    }

    /// MANIMBLE_TEST_VIDEO=<video file>: insert it through the window with two pauses, then change the pauses;
    /// video.log and video-*.png in MANIMBLE_TEST_OUT.
    async Task VideoTest(string file)
    {
        var dir = Environment.GetEnvironmentVariable("MANIMBLE_TEST_OUT") ?? Path.GetTempPath();
        Directory.CreateDirectory(dir);
        var log = Path.Combine(dir, "video.log");
        File.WriteAllText(log, "");
        void Log(string s) => File.AppendAllText(log, s + Environment.NewLine);
        void Shot(string name, Window w)
        {
            if (w.Content is not FrameworkElement root || root.ActualWidth < 1) return;
            var rtb = new RenderTargetBitmap((int)root.ActualWidth, (int)root.ActualHeight, 96, 96, PixelFormats.Pbgra32);
            var dv = new DrawingVisual();
            using (var dc = dv.RenderOpen())
            {
                dc.DrawRectangle(SystemColors.WindowBrush, null, new Rect(0, 0, root.ActualWidth, root.ActualHeight));
                dc.DrawRectangle(new VisualBrush(root), null, new Rect(0, 0, root.ActualWidth, root.ActualHeight));
            }
            rtb.Render(dv);
            var enc = new PngBitmapEncoder();
            enc.Frames.Add(BitmapFrame.Create(rtb));
            using var f = File.Create(Path.Combine(dir, $"video-{name}.png"));
            enc.Save(f);
        }
        string State()
        {
            var v = scene?.Objects?.FirstOrDefault(kv => kv.Value.Kind == "video").Value?.Video;
            return $"builds {scene?.Stops?.Count ?? 0}, at {stopIndex}, selection {Single}, video "
                + (v?.Pauses == null ? "-" : string.Join(" | ", v.Pauses.Select(p => FormattableString.Invariant($"{p.Time} {p.Text}")))) + $", sound {v?.Sound?.ToString() ?? "none"}";
        }
        async Task<VideoWindow?> Opened()
        {
            for (int i = 0; i < 100 && videoWindow?.Ready != true; i++) await Task.Delay(100);
            return videoWindow;
        }
        async Task Settled() { await Task.Delay(200); while (queuedEdits > 0) await Task.Delay(100); await Task.Delay(500); }
        try
        {
            for (int i = 0; i < 600 && (scene == null || !canvas.HasSlide); i++) await Task.Delay(100);
            _ = Dispatcher.InvokeAsync(() => OpenVideoWindow(file));
            if (await Opened() is not { } w) { Log("no window"); return; }
            w.TestPause(2, "First point"); w.TestPause(4, "");
            await Task.Delay(500);
            Log("window: " + w.TestState); Shot("insert", w);
            Log("played: " + await w.TestPlay());
            w.Commit();
            await Settled();
            Log("inserted: " + State()); Shot("inserted", this);
            _ = Dispatcher.InvokeAsync(() => { if (Single is int s) EditVideoPauses(s); });
            if (await Opened() is not { } e) { Log("no edit window"); return; }
            e.TestPause(3, "Between");
            Log("edit window: " + e.TestState); Shot("edit", e);
            e.Commit();
            await Settled();
            Log("changed: " + State());
        }
        catch (Exception ex) { Log("failed: " + ex); }
        finally { Log("done"); }
    }
}
