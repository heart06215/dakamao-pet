// SPDX-License-Identifier: CC-BY-NC-SA-4.0
// 本项目有权许可的新增贡献适用；上游鸣潮/大卡猫形象的 CC 授权未确认。
// 第三方组件保留原许可，范围及公益声明见《项目开发文档》。
using System;
using System.Linq;
using System.Windows.Threading;

namespace DakamaoPet;

public partial class PetWindow
{
    private const double WalkStride = 30;
    private const double WalkEdgeTolerance = 0.5;
    private bool _walking;
    private bool _walkStopping;
    private int _walkDirection;
    private int _walkGeneration;
    private int _walkBlinkCounter;

    private void StartWalk()
    {
        if (!_petReady) return;
        StopPreview(false);
        CancelSleep(false);
        CancelFall();
        _walking = true;
        _walkStopping = false;
        _walkBlinkCounter = 0;
        _walkGeneration++;
        StopIdleEvents();
        var desktop = GetDesktopWorkArea();
        var right = Math.Max(desktop.Left, desktop.Right - ActualWidth);
        Left = Math.Clamp(Left, desktop.Left, right);
        Top = desktop.Bottom - ActualHeight;
        BeginWalkLeg(Left - desktop.Left > right - Left ? -1 : 1);
    }

    private void BeginWalkLeg(int direction)
    {
        _walkDirection = direction;
        if (GetWalkRoom() <= WalkEdgeTolerance)
        {
            FinishWalk();
            return;
        }

        App.WriteLog($"WALK direction={direction} from={Left:F1} floor={Top:F1}");
        DisplayWalkStage(AnimatType.A_Start, () =>
        {
            if (_walkStopping) FinishWalkLeg();
            else PlayWalkSteps(firstStride: true);
        });
    }

    private void PlayWalkSteps(bool firstStride = false)
    {
        var room = GetWalkRoom();
        if (_walkStopping || room <= WalkEdgeTolerance)
        {
            FinishWalkLeg();
            return;
        }

        var stride = WalkStride * _petScale;
        // Make the last two cycles shorter without stretching their foot timing.
        var distance = room <= stride ? room : Math.Min(stride, room * 0.58);
        if (firstStride && room > 2 * stride) distance *= 0.8;

        var moved = 0d;
        DisplayWalkStage(AnimatType.B_Loop, () =>
        {
            _walkBlinkCounter++;
            if (!_walkStopping && GetWalkRoom() > WalkEdgeTolerance && _walkBlinkCounter % 4 == 0)
                DisplayWalkStage(AnimatType.Single, () => PlayWalkSteps(),
                    _walkDirection < 0 ? "walk_left_blink" : "walk_right_blink");
            else
                PlayWalkSteps();
        }, present: progress =>
        {
            var next = distance * WalkDistanceAt(progress);
            if (next > moved) MoveWalkDistance(next - moved);
            moved = next;
        });
    }

    private static double WalkDistanceAt(double progress)
    {
        // Both 40-frame loops lift and land at frames 5–19 and 25–39.
        // Hold the window steady during the all-paws-down frames between steps.
        static double Step(double frame, int lift, int land)
        {
            var phase = Math.Clamp((frame - lift) / (land - lift), 0, 1);
            return phase * phase * (3 - 2 * phase);
        }

        var frame = 1 + progress * 39;
        return (Step(frame, 5, 19) + Step(frame, 25, 39)) * 0.5;
    }

    private double GetWalkRoom()
    {
        var desktop = GetDesktopWorkArea();
        var right = Math.Max(desktop.Left, desktop.Right - ActualWidth);
        return _walkDirection < 0 ? Left - desktop.Left : right - Left;
    }

    private void MoveWalkDistance(double distance)
    {
        var desktop = GetDesktopWorkArea();
        var right = Math.Max(desktop.Left, desktop.Right - ActualWidth);
        Left = Math.Clamp(Left + _walkDirection * distance, desktop.Left, right);
        Top = desktop.Bottom - ActualHeight;
    }

    private void FinishWalkLeg()
    {
        DisplayWalkStage(AnimatType.C_End, () =>
        {
            if (_walkStopping) FinishWalk();
            else BeginWalkLeg(-_walkDirection);
        });
    }

    private void DisplayWalkStage(AnimatType stage, Action after, string? overrideName = null,
        Action<double>? present = null)
    {
        var generation = _walkGeneration;
        var name = overrideName ?? (_walkDirection < 0 ? "walk_left" : "walk_right");
        var animation = _previewActions[name].First(item => item.Phase == stage);
        void Dispatch(Action continuation) => Dispatcher.BeginInvoke(() =>
        {
            if (_walking && generation == _walkGeneration) continuation();
        }, DispatcherPriority.Render);

        DisplayAnimation(animation, () => Dispatch(after), new FluidTimeline(
            () => ActionRing.IsOpen || SizePopup.IsOpen || _settingsPage != null || _declarationPage != null,
            present,
            () => Dispatch(() =>
            {
                App.WriteLog($"WALK sequence_unavailable {name}/{stage}");
                FinishWalk();
            })));
    }

    private void StopWalk(Action? after = null)
    {
        if (!_walking)
        {
            after?.Invoke();
            return;
        }
        _walkStopping = true;
        _pendingAction = after;
        App.WriteLog("WALK settle_requested");
    }

    private void FinishWalk()
    {
        CancelWalk();
        App.WriteLog($"WALK stopped left={Left:F1} top={Top:F1}");
        FinishAction();
    }

    private void CancelWalk()
    {
        if (!_walking) return;
        _walking = false;
        _walkStopping = false;
        _walkGeneration++;
        StopFluidPlayback();
    }
}
