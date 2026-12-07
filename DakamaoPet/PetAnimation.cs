// SPDX-License-Identifier: CC-BY-NC-SA-4.0
namespace DakamaoPet;

internal enum AnimatType { A_Start, B_Loop, C_End, Single }

internal sealed record PetAnimation(string Name, AnimatType Phase, int Count, int DurationMs)
{
    public bool IsLoop => Phase == AnimatType.B_Loop || Name is "default_breathe" or "falling";
    public bool IsTouch => Name.StartsWith("touch_head_", StringComparison.Ordinal) || IsBodyTouch;
    public bool IsBodyTouch => Name.StartsWith("touch_body_", StringComparison.Ordinal);
}
