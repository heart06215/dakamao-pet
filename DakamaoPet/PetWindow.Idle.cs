// SPDX-License-Identifier: CC-BY-NC-SA-4.0
using System.Windows.Threading;

namespace DakamaoPet;

public partial class PetWindow
{
    private static readonly string[] IdleActions =
    [
        "idel_blink", "idel_doze", "idel_groom", "idel_look_around", "idel_yawn",
        "idel_stretch", "idel_tail_swish", "idel_sleep"
    ];
    private DispatcherTimer? _idleTimer;

    private void StartIdleEvents()
    {
        if (!_petReady || _idleTimer?.IsEnabled == true) return;
        if (_idleTimer is null)
        {
            _idleTimer = new DispatcherTimer(DispatcherPriority.Background);
            _idleTimer.Tick += PlayRandomIdle;
        }
        _idleTimer.Interval = TimeSpan.FromSeconds(Random.Shared.Next(12, 28));
        _idleTimer.Start();
    }

    private void StopIdleEvents() => _idleTimer?.Stop();

    private void PlayRandomIdle(object? sender, EventArgs args)
    {
        StopIdleEvents();
        if (_walking || _sleepAction != null || _previewSequence != null || _handleDragging || _falling || _landing ||
            ActionRing.IsOpen || SizePopup.IsOpen || _settingsPage != null || _declarationPage != null)
        {
            StartIdleEvents();
            return;
        }

        var action = IdleActions[Random.Shared.Next(IdleActions.Length)];
        if (_previewActions.TryGetValue(action, out var stages))
            PlayPreviewSequence(stages);
        else
            StartIdleEvents();
    }
}
