//!PARAM PTS
//!TYPE DYNAMIC float
0.0

//!PARAM splash_start
//!TYPE float
0.0

//!PARAM splash_end
//!TYPE float
0.0

//!PARAM splash_fade_in
//!TYPE float
0.0

//!PARAM splash_fade_out
//!TYPE float
0.0

//!HOOK OUTPUT
//!BIND HOOKED
//!DESC Splash fade
vec4 hook() {
    vec4 pixel = HOOKED_tex(HOOKED_pos);
    float opacity = 1.0;
    if (splash_fade_in > 0.0) {
        opacity *= clamp((PTS - splash_start) / splash_fade_in, 0.0, 1.0);
    }
    if (splash_fade_out > 0.0) {
        opacity *= clamp((splash_end - PTS) / splash_fade_out, 0.0, 1.0);
    }
    return vec4(pixel.rgb * opacity, pixel.a);
}
