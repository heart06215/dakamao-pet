// SPDX-License-Identifier: CC-BY-NC-SA-4.0
using System.Windows.Threading;
using System.Diagnostics;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Imaging;

namespace DakamaoPet;

public partial class PetWindow
{
    private static readonly string[] IdleActions =
    [
        "idel_blink", "idel_doze", "idel_groom", "idel_look_around", "idel_yawn",
        "idel_stretch", "idel_tail_swish", "idel_sleep"
    ];
    private static readonly TimeSpan IdlePoutDelay = TimeSpan.FromMinutes(2);
    private DispatcherTimer? _idleTimer;
    private long _lastPetClick = Stopwatch.GetTimestamp();
    private BitmapSource? _idleNeutralFrame;
    private BitmapSource? _idlePoutFrame;
    private bool _showingIdlePout;

    private void StartIdleEvents()
    {
        if (!_petReady || _showingIdlePout || _idleTimer?.IsEnabled == true) return;
        if (_idleTimer is null)
        {
            _idleTimer = new DispatcherTimer(DispatcherPriority.Background);
            _idleTimer.Tick += PlayRandomIdle;
        }
        var untilPout = IdlePoutDelay - Stopwatch.GetElapsedTime(_lastPetClick);
        var randomDelay = TimeSpan.FromSeconds(Random.Shared.Next(12, 28));
        ScheduleIdleEvent(untilPout < randomDelay ? untilPout : randomDelay);
    }

    private void ScheduleIdleEvent(TimeSpan delay)
    {
        _idleTimer!.Interval = delay > TimeSpan.Zero ? delay : TimeSpan.FromSeconds(1);
        _idleTimer.Start();
    }

    private void StopIdleEvents() => _idleTimer?.Stop();

    private void RecordPetClick()
    {
        _lastPetClick = Stopwatch.GetTimestamp();
        if (!_showingIdlePout) return;
        DisplayNormal();
        StartIdleEvents();
    }

    private void PlayRandomIdle(object? sender, EventArgs args)
    {
        StopIdleEvents();
        if (_walking || _sleepAction != null || _previewSequence != null || _handleDragging || _falling || _landing ||
            ActionRing.IsOpen || SizePopup.IsOpen || _settingsPage != null || _declarationPage != null)
        {
            ScheduleIdleEvent(TimeSpan.FromSeconds(1));
            return;
        }

        if (Stopwatch.GetElapsedTime(_lastPetClick) >= IdlePoutDelay)
        {
            _idlePoutFrame ??= DrawIdlePout(_idleNeutralFrame!);
            StopFluidPlayback();
            PresentFirstFrame(_idlePoutFrame);
            _showingIdlePout = true;
            return;
        }

        var action = IdleActions[Random.Shared.Next(IdleActions.Length)];
        if (_previewActions.TryGetValue(action, out var stages))
            PlayPreviewSequence(stages);
        else
            StartIdleEvents();
    }

    private static BitmapSource DrawIdlePout(BitmapSource neutral)
    {
        var art = new DrawingVisual();
        using (var drawing = art.RenderOpen())
        {
            // The neutral sprite and the expression paths share a 512 px canvas.
            drawing.DrawImage(neutral, new Rect(0, 0, 512, 512));
            var lid = new LinearGradientBrush(Color.FromRgb(230, 220, 222), Color.FromRgb(244, 232, 232), 90);
            var lash = new SolidColorBrush(Color.FromRgb(70, 38, 45));
            var brow = new Pen(new SolidColorBrush(Color.FromRgb(112, 65, 68)), 2.6)
            {
                StartLineCap = PenLineCap.Round, EndLineCap = PenLineCap.Round
            };
            drawing.DrawGeometry(lid, null, Geometry.Parse("M198,287 Q216,282 232,287 L234,298 Q216,293 199,293Z"));
            drawing.DrawGeometry(lid, null, Geometry.Parse("M275,287 Q292,282 310,287 L309,293 Q292,293 275,298Z"));
            drawing.DrawGeometry(lash, null, Geometry.Parse("M198,289 C210,288 226,293 234,294 L234,299 C219,296 209,293 199,294Z"));
            drawing.DrawGeometry(lash, null, Geometry.Parse("M275,294 C285,292 301,288 310,289 L309,294 C298,293 287,296 275,299Z"));
            drawing.DrawGeometry(null, brow, Geometry.Parse("M209,272 Q218,272 229,279 M279,279 Q289,272 298,272"));
            drawing.DrawRoundedRectangle(new SolidColorBrush(Color.FromRgb(246, 240, 239)), null,
                new Rect(242, 316, 22, 10), 4, 4);
            drawing.DrawGeometry(null, new Pen(lash, 1.45) { StartLineCap = PenLineCap.Round, EndLineCap = PenLineCap.Round },
                Geometry.Parse("M246,322 L252,318 L259,322"));
        }

        var bitmap = new RenderTargetBitmap(512, 512, 96, 96, PixelFormats.Pbgra32);
        bitmap.Render(art);
        bitmap.Freeze();
        return bitmap;
    }
}
