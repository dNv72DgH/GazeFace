// Gaze-jump landing ripple: distorts a snapshot of the screen around the
// landing point like a drop hitting water, and lights the wave slopes so
// it also shows on flat (white, black) areas. Compile to ripple.frag.qsb:
//   pyside6-qsb --glsl "100 es,120,150" --hlsl 50 --msl 12 \
//       -o ripple.frag.qsb ripple.frag
// Only the moving wave band is drawn (alpha follows the wave envelope), so
// the live screen shows everywhere else and a changing picture under it
// (a video) is never frozen as a square.
#version 440

layout(location = 0) in vec2 qt_TexCoord0;
layout(location = 0) out vec4 fragColor;

layout(std140, binding = 0) uniform buf {
    mat4 qt_Matrix;
    float qt_Opacity;
    float t;          // progress 0 -> 1
    float amp;        // largest displacement, in px of the snapshot
    float radius;     // wavefront travel at t = 1, in px of the snapshot
    vec2 center;      // landing point, in px of the snapshot
    vec2 texSize;     // snapshot size in px
    vec4 tint;        // highlight colour (white, or the snap cue colour)
    float tintMix;    // 0 = none; >0 strength of the tint filter (0..1)
};

layout(binding = 1) uniform sampler2D source;

void main() {
    vec2 px = qt_TexCoord0 * texSize;
    vec2 d = px - center;
    float r = length(d) / radius;           // 0 at the centre, 1 = far edge
    float front = 0.12 + t * 0.88;          // wavefront position
    float band = 0.16 + t * 0.10;           // wave packet width
    float x = (r - front) / band;
    // Gaussian packet that dies out over time and near the edge.
    float env = exp(-x * x) * (1.0 - t) * (1.0 - smoothstep(0.85, 1.0, r));
    float phase = x * 7.0;
    float wave = sin(phase) * env;
    float slope = cos(phase) * env;
    vec2 dir = r > 1e-4 ? d / length(d) : vec2(0.0);
    vec2 uv = (px - dir * wave * amp) / texSize;
    vec3 c = texture(source, uv).rgb;
    // Snap cue: a light colour filter (multiply) over the whole wave
    // packet, so it shows on white too without striping it.
    c = mix(c, c * tint.rgb, clamp(env * 2.0, 0.0, 1.0) * tintMix);
    // Crest facing the light brightens, trough darkens.
    c += vec3(max(slope, 0.0) * 0.45);
    c -= vec3(max(-slope, 0.0) * 0.22);
    float a = clamp(env * 3.0, 0.0, 1.0);
    fragColor = vec4(clamp(c, 0.0, 1.0) * a, a) * qt_Opacity;
}
