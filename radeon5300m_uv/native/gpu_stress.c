/*
 * Headless EGL + OpenGL ES 3.1 GPU stability, 3D artifact, and VRAM/ALU verifier
 * targeting a specific DRM render node (e.g. /dev/dri/renderD129).
 *
 * Compile:
 *   gcc -O2 -Wall -Wextra gpu_stress.c -o gpu_stress -lEGL -lGLESv2 -lm
 */

#define _POSIX_C_SOURCE 200809L

#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl31.h>

#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#ifndef EGL_PLATFORM_DEVICE_EXT
#define EGL_PLATFORM_DEVICE_EXT 0x313F
#endif
#ifndef EGL_DRM_DEVICE_FILE_EXT
#define EGL_DRM_DEVICE_FILE_EXT 0x3233
#endif
#ifndef EGL_DRM_RENDER_NODE_FILE_EXT
#define EGL_DRM_RENDER_NODE_FILE_EXT 0x3377
#endif
#ifndef EGL_NO_CONFIG_KHR
#define EGL_NO_CONFIG_KHR ((EGLConfig)0)
#endif

typedef enum {
    MODE_SHADER = 0,
    MODE_VRAM = 1,
    MODE_TRANSIENT = 2,
    MODE_GPU_ALL = 3,
} StressMode;

static volatile sig_atomic_t g_stop = 0;

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static double now_monotonic_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static void sleep_interruptible_ms(int total_ms) {
    int left = total_ms;
    while (left > 0 && !g_stop) {
        int chunk = left > 20 ? 20 : left;
        struct timespec req;
        req.tv_sec = chunk / 1000;
        req.tv_nsec = (long)(chunk % 1000) * 1000000L;
        nanosleep(&req, NULL);
        left -= chunk;
    }
}

static void print_json_escaped(const char *s) {
    putchar('"');
    if (s != NULL) {
        for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
            if (*p == '"' || *p == '\\') {
                putchar('\\');
                putchar(*p);
            } else if (*p == '\n') {
                fputs("\\n", stdout);
            } else if (*p == '\r') {
                fputs("\\r", stdout);
            } else if (*p < 0x20) {
                putchar(' ');
            } else {
                putchar(*p);
            }
        }
    }
    putchar('"');
}

static void emit_error_json(const char *msg) {
    fputs("{\"type\":\"error\",\"message\":", stdout);
    print_json_escaped(msg);
    fputs("}\n", stdout);
    fflush(stdout);
}

static GLuint compile_shader(GLenum type, const char *src, char *err_buf, size_t err_cap) {
    GLuint sh = glCreateShader(type);
    if (!sh) {
        snprintf(err_buf, err_cap, "glCreateShader failed");
        return 0;
    }
    glShaderSource(sh, 1, &src, NULL);
    glCompileShader(sh);
    GLint ok = 0;
    glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        glGetShaderInfoLog(sh, (GLsizei)err_cap, NULL, err_buf);
        glDeleteShader(sh);
        return 0;
    }
    return sh;
}

static GLuint link_program(GLuint *shaders, int count, char *err_buf, size_t err_cap) {
    GLuint prog = glCreateProgram();
    if (!prog) {
        snprintf(err_buf, err_cap, "glCreateProgram failed");
        return 0;
    }
    for (int i = 0; i < count; ++i) {
        glAttachShader(prog, shaders[i]);
    }
    glLinkProgram(prog);
    GLint ok = 0;
    glGetProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        glGetProgramInfoLog(prog, (GLsizei)err_cap, NULL, err_buf);
        glDeleteProgram(prog);
        return 0;
    }
    return prog;
}

static const char *VERT_FULLSCREEN_SRC =
    "#version 310 es\n"
    "void main() {\n"
    "    float x = (gl_VertexID == 1) ? 3.0 : -1.0;\n"
    "    float y = (gl_VertexID == 2) ? 3.0 : -1.0;\n"
    "    gl_Position = vec4(x, y, 0.0, 1.0);\n"
    "}\n";

static const char *FRAG_STRESS_SRC =
    "#version 310 es\n"
    "precision highp float;\n"
    "uniform float u_seed;\n"
    "uniform vec2 u_res;\n"
    "uniform int u_iters;\n"
    "out vec4 o_color;\n"
    "\n"
    "vec2 rot2(vec2 p, float a) {\n"
    "    float s = sin(a);\n"
    "    float c = cos(a);\n"
    "    return vec2(c * p.x - s * p.y, s * p.x + c * p.y);\n"
    "}\n"
    "\n"
    "float map_scene(vec3 p, float t) {\n"
    "    vec3 z = p;\n"
    "    float dr = 1.0;\n"
    "    float r = 0.0;\n"
    "    for (int k = 0; k < 5; ++k) {\n"
    "        r = length(z);\n"
    "        if (r > 2.2) break;\n"
    "        float theta = acos(clamp(z.z / max(r, 1e-4), -1.0, 1.0)) * 6.0 + t * 0.25;\n"
    "        float phi = atan(z.y, z.x) * 6.0;\n"
    "        float zr = pow(r, 5.0);\n"
    "        dr = pow(r, 4.0) * 5.0 * dr + 1.0;\n"
    "        float st = sin(theta);\n"
    "        z = zr * vec3(st * cos(phi), st * sin(phi), cos(theta)) + p;\n"
    "    }\n"
    "    float g = abs(dot(sin(p * 3.1), cos(p.yzx * 2.7))) * 0.14;\n"
    "    return min(0.5 * log(max(r, 1e-4)) * r / max(dr, 1e-3), length(p) - 0.85 + g);\n"
    "}\n"
    "\n"
    "void main() {\n"
    "    vec2 uv = (gl_FragCoord.xy - 0.5 * u_res) / min(u_res.x, u_res.y);\n"
    "    vec3 ro = vec3(0.0, 0.0, 2.35);\n"
    "    vec3 rd = normalize(vec3(uv, -1.65));\n"
    "    ro.xz = rot2(ro.xz, 0.45 + 0.17 * u_seed);\n"
    "    rd.xz = rot2(rd.xz, 0.45 + 0.17 * u_seed);\n"
    "    rd.xy = rot2(rd.xy, 0.20 * sin(u_seed * 0.37));\n"
    "\n"
    "    float dist_tot = 0.0;\n"
    "    float trap = 100.0;\n"
    "    vec3 acc = vec3(0.0);\n"
    "    for (int i = 0; i < 128; ++i) {\n"
    "        if (i >= u_iters) break;\n"
    "        vec3 pos = ro + rd * dist_tot;\n"
    "        float d = map_scene(pos, u_seed);\n"
    "        trap = min(trap, abs(d) + 0.08 * dot(pos, pos));\n"
    "        acc += exp(-abs(d) * 7.0) * vec3(\n"
    "            0.5 + 0.5 * sin(float(i) * 0.21 + pos.x * 2.0),\n"
    "            0.5 + 0.5 * cos(float(i) * 0.17 + pos.y * 2.0),\n"
    "            0.5 + 0.5 * sin(float(i) * 0.31 + pos.z * 2.0)\n"
    "        ) * 0.04;\n"
    "        dist_tot += clamp(abs(d) * 0.55 + 0.004, 0.004, 0.22);\n"
    "        if (dist_tot > 4.2) break;\n"
    "    }\n"
    "    float ring = 0.5 + 0.5 * sin(dist_tot * 9.0 + trap * 14.0 + u_seed * 0.1);\n"
    "    vec3 col = clamp(acc * 0.85 + vec3(ring * 0.35, trap * 0.25, 0.18 + 0.4 * ring), 0.0, 1.0);\n"
    "    o_color = vec4(col, 1.0);\n"
    "}\n";

static const char *COMP_FILL_ALU_SRC =
    "#version 310 es\n"
    "layout(local_size_x = 256, local_size_y = 1, local_size_z = 1) in;\n"
    "layout(std430, binding = 0) buffer VramBuf {\n"
    "    uint data[];\n"
    "} vram_buf;\n"
    "layout(std430, binding = 1) buffer ErrBuf {\n"
    "    uint err_vram;\n"
    "    uint err_alu;\n"
    "    uint bad_idx;\n"
    "    uint bad_xor;\n"
    "} err_buf;\n"
    "uniform uint u_count;\n"
    "uniform uint u_stride;\n"
    "uniform uint u_pass;\n"
    "uniform int u_alu_rounds;\n"
    "\n"
    "uint wang_hash(uint a) {\n"
    "    a = (a ^ 61u) ^ (a >> 16);\n"
    "    a *= 9u;\n"
    "    a = a ^ (a >> 4);\n"
    "    a *= 0x27d4eb2du;\n"
    "    a = a ^ (a >> 15);\n"
    "    return a;\n"
    "}\n"
    "\n"
    "uint pattern_for(uint idx, uint pass_id) {\n"
    "    uint m = pass_id & 3u;\n"
    "    if (m == 0u) {\n"
    "        return wang_hash(idx ^ (pass_id * 0x9e3779b9u));\n"
    "    } else if (m == 1u) {\n"
    "        uint base = ((idx ^ pass_id) & 1u) == 0u ? 0x55555555u : 0xAAAAAAAAu;\n"
    "        return base ^ (idx * 0x45d9f3bu);\n"
    "    } else if (m == 2u) {\n"
    "        return (0x01010101u << ((idx + pass_id) & 7u)) ^ wang_hash(idx);\n"
    "    } else {\n"
    "        return ~wang_hash(idx + pass_id * 1664525u);\n"
    "    }\n"
    "}\n"
    "\n"
    "void main() {\n"
    "    uint gid = gl_GlobalInvocationID.x;\n"
    "    uint alu_bad = 0u;\n"
    "    for (uint i = gid; i < u_count; i += u_stride) {\n"
    "        uint pat = pattern_for(i, u_pass);\n"
    "        vram_buf.data[i] = pat;\n"
    "\n"
    "        uint l = pat & 0xFFFFu;\n"
    "        uint r = (pat >> 16) & 0xFFFFu;\n"
    "        uint ol = l;\n"
    "        uint or_ = r;\n"
    "        for (int k = 0; k < u_alu_rounds; ++k) {\n"
    "            uint f = ((r * 37476u + uint(k) * 19231u) ^ (r >> 5)) & 0xFFFFu;\n"
    "            uint nl = r;\n"
    "            uint nr = l ^ f;\n"
    "            l = nl;\n"
    "            r = nr;\n"
    "        }\n"
    "        for (int k = u_alu_rounds - 1; k >= 0; --k) {\n"
    "            uint pr = l;\n"
    "            uint f = ((pr * 37476u + uint(k) * 19231u) ^ (pr >> 5)) & 0xFFFFu;\n"
    "            uint pl = r ^ f;\n"
    "            l = pl;\n"
    "            r = pr;\n"
    "        }\n"
    "        if (l != ol || r != or_) {\n"
    "            alu_bad += 1u;\n"
    "        }\n"
    "    }\n"
    "    if (gid < 65536u) {\n"
    "        float a = float(gid & 2047u) * 0.00306796f + float(u_pass & 31u) * 0.13f;\n"
    "        float s = sin(a);\n"
    "        float c = cos(a);\n"
    "        float id = s * s + c * c;\n"
    "        if (abs(id - 1.0f) > 5e-4f || isnan(id) || isinf(id)) {\n"
    "            alu_bad += 1u;\n"
    "        }\n"
    "    }\n"
    "    if (alu_bad > 0u) {\n"
    "        atomicAdd(err_buf.err_alu, alu_bad);\n"
    "    }\n"
    "}\n";

static const char *COMP_VERIFY_VRAM_SRC =
    "#version 310 es\n"
    "layout(local_size_x = 256, local_size_y = 1, local_size_z = 1) in;\n"
    "layout(std430, binding = 0) buffer VramBuf {\n"
    "    uint data[];\n"
    "} vram_buf;\n"
    "layout(std430, binding = 1) buffer ErrBuf {\n"
    "    uint err_vram;\n"
    "    uint err_alu;\n"
    "    uint bad_idx;\n"
    "    uint bad_xor;\n"
    "} err_buf;\n"
    "uniform uint u_count;\n"
    "uniform uint u_stride;\n"
    "uniform uint u_pass;\n"
    "\n"
    "uint wang_hash(uint a) {\n"
    "    a = (a ^ 61u) ^ (a >> 16);\n"
    "    a *= 9u;\n"
    "    a = a ^ (a >> 4);\n"
    "    a *= 0x27d4eb2du;\n"
    "    a = a ^ (a >> 15);\n"
    "    return a;\n"
    "}\n"
    "\n"
    "uint pattern_for(uint idx, uint pass_id) {\n"
    "    uint m = pass_id & 3u;\n"
    "    if (m == 0u) {\n"
    "        return wang_hash(idx ^ (pass_id * 0x9e3779b9u));\n"
    "    } else if (m == 1u) {\n"
    "        uint base = ((idx ^ pass_id) & 1u) == 0u ? 0x55555555u : 0xAAAAAAAAu;\n"
    "        return base ^ (idx * 0x45d9f3bu);\n"
    "    } else if (m == 2u) {\n"
    "        return (0x01010101u << ((idx + pass_id) & 7u)) ^ wang_hash(idx);\n"
    "    } else {\n"
    "        return ~wang_hash(idx + pass_id * 1664525u);\n"
    "    }\n"
    "}\n"
    "\n"
    "void main() {\n"
    "    uint gid = gl_GlobalInvocationID.x;\n"
    "    for (uint i = gid; i < u_count; i += u_stride) {\n"
    "        uint expected = pattern_for(i, u_pass);\n"
    "        uint got = vram_buf.data[i];\n"
    "        if (got != expected) {\n"
    "            uint prev = atomicAdd(err_buf.err_vram, 1u);\n"
    "            if (prev == 0u) {\n"
    "                err_buf.bad_idx = i;\n"
    "                err_buf.bad_xor = got ^ expected;\n"
    "            }\n"
    "        }\n"
    "    }\n"
    "}\n";

typedef struct {
    GLuint vao;
    GLuint fbo;
    GLuint tex;
    GLuint prog;
    GLint loc_seed;
    GLint loc_res;
    GLint loc_iters;
    int width;
    int height;
    int iters;
    int burn_frames;
    uint8_t *golden_buf;
    uint8_t *cur_buf;
    size_t buf_bytes;
} ShaderContext;

typedef struct {
    GLuint fill_prog;
    GLint fill_loc_count;
    GLint fill_loc_stride;
    GLint fill_loc_pass;
    GLint fill_loc_rounds;
    GLuint verify_prog;
    GLint ver_loc_count;
    GLint ver_loc_stride;
    GLint ver_loc_pass;
    GLuint vram_ssbo;
    GLuint err_ssbo;
    uint32_t word_count;
    uint32_t num_groups;
    uint32_t stride;
    int alu_rounds;
    int vram_mb;
} VramContext;

static int init_shader_context(ShaderContext *sc, int intensity, char *err_buf, size_t err_cap) {
    memset(sc, 0, sizeof(*sc));
    if (intensity <= 1) {
        sc->width = 768;
        sc->height = 768;
        sc->iters = 48;
        sc->burn_frames = 3;
    } else if (intensity == 2) {
        sc->width = 1024;
        sc->height = 1024;
        sc->iters = 72;
        sc->burn_frames = 5;
    } else {
        sc->width = 1280;
        sc->height = 1280;
        sc->iters = 104;
        sc->burn_frames = 7;
    }

    GLuint vs = compile_shader(GL_VERTEX_SHADER, VERT_FULLSCREEN_SRC, err_buf, err_cap);
    if (!vs) return 0;
    GLuint fs = compile_shader(GL_FRAGMENT_SHADER, FRAG_STRESS_SRC, err_buf, err_cap);
    if (!fs) {
        glDeleteShader(vs);
        return 0;
    }
    GLuint pair[2] = {vs, fs};
    sc->prog = link_program(pair, 2, err_buf, err_cap);
    glDeleteShader(vs);
    glDeleteShader(fs);
    if (!sc->prog) return 0;

    sc->loc_seed = glGetUniformLocation(sc->prog, "u_seed");
    sc->loc_res = glGetUniformLocation(sc->prog, "u_res");
    sc->loc_iters = glGetUniformLocation(sc->prog, "u_iters");

    glGenVertexArrays(1, &sc->vao);
    glGenTextures(1, &sc->tex);
    glBindTexture(GL_TEXTURE_2D, sc->tex);
    glTexStorage2D(GL_TEXTURE_2D, 1, GL_RGBA8, sc->width, sc->height);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);

    glGenFramebuffers(1, &sc->fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, sc->fbo);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, sc->tex, 0);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) {
        snprintf(err_buf, err_cap, "FBO incomplete for %dx%d", sc->width, sc->height);
        return 0;
    }

    sc->buf_bytes = (size_t)sc->width * (size_t)sc->height * 4u;
    sc->golden_buf = (uint8_t *)malloc(sc->buf_bytes);
    sc->cur_buf = (uint8_t *)malloc(sc->buf_bytes);
    if (!sc->golden_buf || !sc->cur_buf) {
        snprintf(err_buf, err_cap, "Out of host memory allocating pixel buffers");
        return 0;
    }

    glViewport(0, 0, sc->width, sc->height);
    glDisable(GL_DITHER);
    glUseProgram(sc->prog);
    glBindVertexArray(sc->vao);
    glUniform2f(sc->loc_res, (float)sc->width, (float)sc->height);
    glUniform1i(sc->loc_iters, sc->iters);

    /* Exercise varying u_seed before golden capture so driver shader variants settle */
    glUniform1f(sc->loc_seed, 0.27f);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    glUniform1f(sc->loc_seed, 0.91f);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    glFinish();

    /* Capture golden reference frame for u_seed = 0.0f */
    glUniform1f(sc->loc_seed, 0.0f);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    glFinish();
    glPixelStorei(GL_PACK_ALIGNMENT, 4);
    glReadPixels(0, 0, sc->width, sc->height, GL_RGBA, GL_UNSIGNED_BYTE, sc->golden_buf);

    /* Ensure the golden image has real rendered variance (not blank/all-same) */
    uint8_t min_l = 255, max_l = 0;
    size_t step = sc->buf_bytes / 2048u;
    if (step < 4u) step = 4u;
    for (size_t off = 0; off + 2 < sc->buf_bytes; off += step * 4u) {
        uint8_t v = (uint8_t)((sc->golden_buf[off] + sc->golden_buf[off + 1] + sc->golden_buf[off + 2]) / 3u);
        if (v < min_l) min_l = v;
        if (v > max_l) max_l = v;
    }
    if ((int)max_l - (int)min_l < 15) {
        snprintf(err_buf, err_cap, "Rendered golden frame lacked expected variance (min=%u max=%u)", min_l, max_l);
        return 0;
    }
    return 1;
}

static void destroy_shader_context(ShaderContext *sc) {
    if (sc->fbo) glDeleteFramebuffers(1, &sc->fbo);
    if (sc->tex) glDeleteTextures(1, &sc->tex);
    if (sc->vao) glDeleteVertexArrays(1, &sc->vao);
    if (sc->prog) glDeleteProgram(sc->prog);
    free(sc->golden_buf);
    free(sc->cur_buf);
}

/* Bench mode: frame times in a ring buffer, first BENCH_WARMUP_S seconds discarded. */
#define BENCH_RING_CAP 20000
#define BENCH_WARMUP_S 5.0
static int g_bench = 0;
static double g_bench_t0 = 0.0;
static double g_frame_ring[BENCH_RING_CAP];
static size_t g_frame_head = 0;
static size_t g_frame_count = 0;

static double g_last_frame_done = 0.0;

/* Record the interval between consecutive completed frames (not draw duration).
 * The baseline is the first frame completed after warm-up. */
static void bench_frame_done(void) {
    if (!g_bench) return;
    double now = now_monotonic_s();
    if (now - g_bench_t0 < BENCH_WARMUP_S) return;
    if (g_last_frame_done == 0.0) {
        g_last_frame_done = now;
        return;
    }
    double dt_ms = (now - g_last_frame_done) * 1000.0;
    g_last_frame_done = now;
    g_frame_ring[g_frame_head] = dt_ms;
    g_frame_head = (g_frame_head + 1) % BENCH_RING_CAP;
    if (g_frame_count < BENCH_RING_CAP) g_frame_count += 1;
}

static int cmp_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

/* Nearest-rank percentile on a sorted copy; 0.0 when no samples. */
static void bench_percentiles(double *p50, double *p99) {
    *p50 = 0.0;
    *p99 = 0.0;
    if (g_frame_count == 0) return;
    double *tmp = (double *)malloc(g_frame_count * sizeof(double));
    if (!tmp) return;
    memcpy(tmp, g_frame_ring, g_frame_count * sizeof(double));
    qsort(tmp, g_frame_count, sizeof(double), cmp_double);
    size_t i50 = (size_t)ceil(0.50 * (double)g_frame_count);
    size_t i99 = (size_t)ceil(0.99 * (double)g_frame_count);
    *p50 = tmp[(i50 > 0 ? i50 : 1) - 1];
    *p99 = tmp[(i99 > 0 ? i99 : 1) - 1];
    free(tmp);
}

static void run_shader_pass(
    ShaderContext *sc,
    uint64_t pass_idx,
    int transient_pulse,
    uint64_t *frames_done,
    uint64_t *artifact_pixels,
    uint32_t *max_delta,
    uint64_t *gl_errors,
    double *max_frame_ms
) {
    glBindFramebuffer(GL_FRAMEBUFFER, sc->fbo);
    glViewport(0, 0, sc->width, sc->height);
    glUseProgram(sc->prog);
    glBindVertexArray(sc->vao);
    glUniform2f(sc->loc_res, (float)sc->width, (float)sc->height);
    glUniform1i(sc->loc_iters, sc->iters);

    if (g_bench) {
        /* Fixed workload: same seeds and burn count on every pass. */
        pass_idx = 0;
        transient_pulse = 0;
    }
    int burn = transient_pulse ? (sc->burn_frames + 2) : sc->burn_frames;
    for (int f = 0; f < burn && !g_stop; ++f) {
        double t0 = now_monotonic_s();
        glUniform1f(sc->loc_seed, (float)(pass_idx * 7u + (uint64_t)f + 1u) * 0.13f);
        glDrawArrays(GL_TRIANGLES, 0, 3);
        glFinish();
        double dt_ms = (now_monotonic_s() - t0) * 1000.0;
        if (dt_ms > *max_frame_ms) *max_frame_ms = dt_ms;
        bench_frame_done();
        *frames_done += 1;
    }
    if (g_stop) return;

    /* Deterministic verification frame (u_seed = 0.0f) */
    double t0 = now_monotonic_s();
    glUniform1f(sc->loc_seed, 0.0f);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    glFinish();
    double dt_ms = (now_monotonic_s() - t0) * 1000.0;
    if (dt_ms > *max_frame_ms) *max_frame_ms = dt_ms;
    bench_frame_done();
    *frames_done += 1;

    glPixelStorei(GL_PACK_ALIGNMENT, 4);
    glReadPixels(0, 0, sc->width, sc->height, GL_RGBA, GL_UNSIGNED_BYTE, sc->cur_buf);

    size_t npx = (size_t)sc->width * (size_t)sc->height;
    const uint32_t *gold32 = (const uint32_t *)sc->golden_buf;
    const uint32_t *cur32 = (const uint32_t *)sc->cur_buf;
    for (size_t i = 0; i < npx; ++i) {
        if (gold32[i] != cur32[i]) {
            *artifact_pixels += 1;
            const uint8_t *gp = sc->golden_buf + i * 4u;
            const uint8_t *cp = sc->cur_buf + i * 4u;
            for (int c = 0; c < 3; ++c) {
                int d = (int)gp[c] - (int)cp[c];
                if (d < 0) d = -d;
                if ((uint32_t)d > *max_delta) *max_delta = (uint32_t)d;
            }
        }
    }

    while (glGetError() != GL_NO_ERROR) {
        *gl_errors += 1;
    }

    if (transient_pulse && !g_stop) {
        /* Brief idle valley so V/F drops before next load spike */
        sleep_interruptible_ms(220);
    }
}

static int init_vram_context(VramContext *vc, int vram_mb, int intensity, char *err_buf, size_t err_cap) {
    memset(vc, 0, sizeof(*vc));
    vc->vram_mb = vram_mb;
    vc->alu_rounds = (intensity <= 1) ? 8 : ((intensity == 2) ? 14 : 22);

    GLuint c1 = compile_shader(GL_COMPUTE_SHADER, COMP_FILL_ALU_SRC, err_buf, err_cap);
    if (!c1) return 0;
    vc->fill_prog = link_program(&c1, 1, err_buf, err_cap);
    glDeleteShader(c1);
    if (!vc->fill_prog) return 0;

    GLuint c2 = compile_shader(GL_COMPUTE_SHADER, COMP_VERIFY_VRAM_SRC, err_buf, err_cap);
    if (!c2) return 0;
    vc->verify_prog = link_program(&c2, 1, err_buf, err_cap);
    glDeleteShader(c2);
    if (!vc->verify_prog) return 0;

    vc->fill_loc_count = glGetUniformLocation(vc->fill_prog, "u_count");
    vc->fill_loc_stride = glGetUniformLocation(vc->fill_prog, "u_stride");
    vc->fill_loc_pass = glGetUniformLocation(vc->fill_prog, "u_pass");
    vc->fill_loc_rounds = glGetUniformLocation(vc->fill_prog, "u_alu_rounds");

    vc->ver_loc_count = glGetUniformLocation(vc->verify_prog, "u_count");
    vc->ver_loc_stride = glGetUniformLocation(vc->verify_prog, "u_stride");
    vc->ver_loc_pass = glGetUniformLocation(vc->verify_prog, "u_pass");

    size_t vram_bytes = (size_t)vram_mb * 1024u * 1024u;
    vc->word_count = (uint32_t)(vram_bytes / 4u);

    GLint max_wg = 32768;
    glGetIntegeri_v(GL_MAX_COMPUTE_WORK_GROUP_COUNT, 0, &max_wg);
    uint32_t desired = (vc->word_count + 255u) / 256u;
    uint32_t cap = (max_wg > 0 && max_wg < 32768) ? (uint32_t)max_wg : 32768u;
    vc->num_groups = desired < cap ? desired : cap;
    if (vc->num_groups == 0) vc->num_groups = 1;
    vc->stride = vc->num_groups * 256u;

    /* Clear any prior error before buffer alloc */
    while (glGetError() != GL_NO_ERROR) {}

    glGenBuffers(1, &vc->vram_ssbo);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, vc->vram_ssbo);
    glBufferData(GL_SHADER_STORAGE_BUFFER, (GLsizeiptr)vram_bytes, NULL, GL_DYNAMIC_COPY);
    GLenum err = glGetError();
    if (err != GL_NO_ERROR) {
        snprintf(err_buf, err_cap, "Failed to allocate %d MB VRAM SSBO (GL error 0x%x)", vram_mb, err);
        return 0;
    }

    uint32_t zero_err[4] = {0u, 0u, 0u, 0u};
    glGenBuffers(1, &vc->err_ssbo);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, vc->err_ssbo);
    glBufferData(GL_SHADER_STORAGE_BUFFER, sizeof(zero_err), zero_err, GL_DYNAMIC_READ);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, 0);
    return 1;
}

static void destroy_vram_context(VramContext *vc) {
    if (vc->vram_ssbo) glDeleteBuffers(1, &vc->vram_ssbo);
    if (vc->err_ssbo) glDeleteBuffers(1, &vc->err_ssbo);
    if (vc->fill_prog) glDeleteProgram(vc->fill_prog);
    if (vc->verify_prog) glDeleteProgram(vc->verify_prog);
}

static void run_vram_pass(
    VramContext *vc,
    uint32_t pass_idx,
    uint64_t *vram_errors,
    uint64_t *alu_errors,
    uint64_t *gl_errors,
    double *max_pass_ms
) {
    double t0 = now_monotonic_s();

    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 0, vc->vram_ssbo);
    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 1, vc->err_ssbo);

    glUseProgram(vc->fill_prog);
    glUniform1ui(vc->fill_loc_count, vc->word_count);
    glUniform1ui(vc->fill_loc_stride, vc->stride);
    glUniform1ui(vc->fill_loc_pass, pass_idx);
    glUniform1i(vc->fill_loc_rounds, vc->alu_rounds);
    glDispatchCompute(vc->num_groups, 1, 1);
    glMemoryBarrier(GL_SHADER_STORAGE_BARRIER_BIT);

    glUseProgram(vc->verify_prog);
    glUniform1ui(vc->ver_loc_count, vc->word_count);
    glUniform1ui(vc->ver_loc_stride, vc->stride);
    glUniform1ui(vc->ver_loc_pass, pass_idx);
    glDispatchCompute(vc->num_groups, 1, 1);
    glMemoryBarrier(GL_BUFFER_UPDATE_BARRIER_BIT);

    glFinish();

    double dt_ms = (now_monotonic_s() - t0) * 1000.0;
    if (dt_ms > *max_pass_ms) *max_pass_ms = dt_ms;

    glBindBuffer(GL_SHADER_STORAGE_BUFFER, vc->err_ssbo);
    uint32_t *ptr = (uint32_t *)glMapBufferRange(
        GL_SHADER_STORAGE_BUFFER, 0, 16, GL_MAP_READ_BIT | GL_MAP_WRITE_BIT
    );
    if (ptr != NULL) {
        *vram_errors += (uint64_t)ptr[0];
        *alu_errors += (uint64_t)ptr[1];
        ptr[0] = 0u;
        ptr[1] = 0u;
        ptr[2] = 0u;
        ptr[3] = 0u;
        glUnmapBuffer(GL_SHADER_STORAGE_BUFFER);
    } else {
        *gl_errors += 1;
    }
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, 0);

    while (glGetError() != GL_NO_ERROR) {
        *gl_errors += 1;
    }
}

static void emit_status_json(
    const char *kind,
    const char *mode_name,
    double elapsed_s,
    uint64_t passes,
    uint64_t frames,
    uint64_t artifact_pixels,
    uint32_t max_delta,
    uint64_t vram_errors,
    uint64_t alu_errors,
    uint64_t gl_errors,
    double max_frame_ms,
    int vram_mb
) {
    double p50 = 0.0, p99 = 0.0;
    bench_percentiles(&p50, &p99);
    double fps = (elapsed_s > 0.05 && frames > 0) ? ((double)frames / elapsed_s) : 0.0;
    printf(
        "{\"type\":\"%s\",\"mode\":\"%s\",\"elapsed_s\":%.2f,\"passes\":%llu,"
        "\"frames\":%llu,\"fps\":%.1f,\"artifact_pixels\":%llu,\"max_pixel_delta\":%u,"
        "\"vram_errors\":%llu,\"alu_errors\":%llu,\"gl_errors\":%llu,"
        "\"max_frame_ms\":%.1f,\"frame_ms_p50\":%.3f,\"frame_ms_p99\":%.3f,\"vram_mb\":%d}\n",
        kind,
        mode_name,
        elapsed_s,
        (unsigned long long)passes,
        (unsigned long long)frames,
        fps,
        (unsigned long long)artifact_pixels,
        max_delta,
        (unsigned long long)vram_errors,
        (unsigned long long)alu_errors,
        (unsigned long long)gl_errors,
        max_frame_ms,
        p50,
        p99,
        vram_mb
    );
    fflush(stdout);
}

int main(int argc, char **argv) {
    const char *render_node = NULL;
    const char *mode_str = "shader";
    StressMode mode = MODE_SHADER;
    int duration_s = 10;
    int intensity = 2;
    int vram_mb = 256;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--render-node") == 0 && i + 1 < argc) {
            render_node = argv[++i];
        } else if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            mode_str = argv[++i];
        } else if (strcmp(argv[i], "--duration") == 0 && i + 1 < argc) {
            duration_s = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--intensity") == 0 && i + 1 < argc) {
            intensity = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--bench") == 0) {
            g_bench = 1;
        } else if (strcmp(argv[i], "--vram-mb") == 0 && i + 1 < argc) {
            vram_mb = atoi(argv[++i]);
        } else {
            emit_error_json("Unknown or incomplete CLI argument");
            return 1;
        }
    }

    if (!render_node || !render_node[0]) {
        emit_error_json("--render-node is required");
        return 1;
    }
    if (strcmp(mode_str, "shader") == 0) {
        mode = MODE_SHADER;
    } else if (strcmp(mode_str, "vram") == 0) {
        mode = MODE_VRAM;
    } else if (strcmp(mode_str, "transient") == 0) {
        mode = MODE_TRANSIENT;
    } else if (strcmp(mode_str, "gpu_all") == 0) {
        mode = MODE_GPU_ALL;
    } else {
        emit_error_json("Unsupported mode (expected shader, vram, transient, or gpu_all)");
        return 1;
    }
    if (g_bench) mode = MODE_SHADER; /* bench: one repeatable shader workload, no VRAM/ALU stage */
    if (intensity < 1) intensity = 1;
    if (intensity > 3) intensity = 3;
    if (g_bench) intensity = 2; /* bench: fixed scene/resolution/burn frames = "high" */
    if (vram_mb < 32) vram_mb = 32;
    if (vram_mb > 1024) vram_mb = 1024;
    if (duration_s < 0) duration_s = 0;

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    PFNEGLQUERYDEVICESEXTPROC p_eglQueryDevicesEXT =
        (PFNEGLQUERYDEVICESEXTPROC)eglGetProcAddress("eglQueryDevicesEXT");
    PFNEGLQUERYDEVICESTRINGEXTPROC p_eglQueryDeviceStringEXT =
        (PFNEGLQUERYDEVICESTRINGEXTPROC)eglGetProcAddress("eglQueryDeviceStringEXT");
    PFNEGLGETPLATFORMDISPLAYEXTPROC p_eglGetPlatformDisplayEXT =
        (PFNEGLGETPLATFORMDISPLAYEXTPROC)eglGetProcAddress("eglGetPlatformDisplayEXT");

    if (!p_eglQueryDevicesEXT || !p_eglQueryDeviceStringEXT || !p_eglGetPlatformDisplayEXT) {
        emit_error_json("Missing EGL device/platform extensions (eglQueryDevicesEXT / eglGetPlatformDisplayEXT)");
        return 1;
    }

    EGLint total_devs = 0;
    if (!p_eglQueryDevicesEXT(0, NULL, &total_devs) || total_devs <= 0) {
        emit_error_json("eglQueryDevicesEXT found no EGL devices");
        return 1;
    }
    if (total_devs > 32) total_devs = 32;
    EGLDeviceEXT devs[32];
    EGLint got_devs = 0;
    if (!p_eglQueryDevicesEXT(total_devs, devs, &got_devs) || got_devs <= 0) {
        emit_error_json("eglQueryDevicesEXT failed to enumerate devices");
        return 1;
    }

    EGLDeviceEXT target_dev = EGL_NO_DEVICE_EXT;
    for (EGLint i = 0; i < got_devs; ++i) {
        const char *rnode = p_eglQueryDeviceStringEXT(devs[i], EGL_DRM_RENDER_NODE_FILE_EXT);
        const char *dnode = p_eglQueryDeviceStringEXT(devs[i], EGL_DRM_DEVICE_FILE_EXT);
        if ((rnode && strcmp(rnode, render_node) == 0) ||
            (dnode && strcmp(dnode, render_node) == 0)) {
            target_dev = devs[i];
            break;
        }
    }
    if (target_dev == EGL_NO_DEVICE_EXT) {
        char msg[256];
        snprintf(msg, sizeof(msg), "Target DRM render node %s not found in EGL device list", render_node);
        emit_error_json(msg);
        return 1;
    }

    EGLDisplay dpy = p_eglGetPlatformDisplayEXT(EGL_PLATFORM_DEVICE_EXT, target_dev, NULL);
    if (dpy == EGL_NO_DISPLAY) {
        emit_error_json("eglGetPlatformDisplayEXT returned EGL_NO_DISPLAY");
        return 1;
    }

    EGLint egl_maj = 0, egl_min = 0;
    if (!eglInitialize(dpy, &egl_maj, &egl_min)) {
        emit_error_json("eglInitialize failed");
        return 1;
    }
    if (!eglBindAPI(EGL_OPENGL_ES_API)) {
        emit_error_json("eglBindAPI(EGL_OPENGL_ES_API) failed");
        eglTerminate(dpy);
        return 1;
    }

    const EGLint cfg_attribs[] = {
        EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
        EGL_NONE,
    };
    EGLConfig cfg = EGL_NO_CONFIG_KHR;
    EGLint num_cfg = 0;
    if (!eglChooseConfig(dpy, cfg_attribs, &cfg, 1, &num_cfg) || num_cfg == 0) {
        cfg = EGL_NO_CONFIG_KHR;
    }

    const EGLint ctx_attribs[] = {
        EGL_CONTEXT_MAJOR_VERSION, 3,
        EGL_CONTEXT_MINOR_VERSION, 1,
        EGL_NONE,
    };
    EGLContext ctx = eglCreateContext(dpy, cfg, EGL_NO_CONTEXT, ctx_attribs);
    if (ctx == EGL_NO_CONTEXT) {
        emit_error_json("eglCreateContext(GLES 3.1) failed");
        eglTerminate(dpy);
        return 1;
    }
    if (!eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, ctx)) {
        emit_error_json("eglMakeCurrent(EGL_NO_SURFACE) failed");
        eglDestroyContext(dpy, ctx);
        eglTerminate(dpy);
        return 1;
    }

    const char *renderer = (const char *)glGetString(GL_RENDERER);
    const char *gl_ver = (const char *)glGetString(GL_VERSION);
    if (!renderer || strstr(renderer, "llvmpipe") || strstr(renderer, "softpipe")) {
        emit_error_json("Refusing software renderer (llvmpipe/softpipe)");
        eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
        eglDestroyContext(dpy, ctx);
        eglTerminate(dpy);
        return 1;
    }

    fputs("{\"type\":\"init\",\"renderer\":", stdout);
    print_json_escaped(renderer);
    fputs(",\"version\":", stdout);
    print_json_escaped(gl_ver);
    fputs(",\"render_node\":", stdout);
    print_json_escaped(render_node);
    fputs("}\n", stdout);
    fflush(stdout);

    int need_shader = (mode == MODE_SHADER || mode == MODE_TRANSIENT || mode == MODE_GPU_ALL);
    int need_vram = (mode == MODE_VRAM || mode == MODE_GPU_ALL);

    ShaderContext sc;
    VramContext vc;
    int sc_ok = 0;
    int vc_ok = 0;
    char err_buf[512];
    err_buf[0] = '\0';

    if (need_shader) {
        sc_ok = init_shader_context(&sc, intensity, err_buf, sizeof(err_buf));
        if (!sc_ok) {
            emit_error_json(err_buf[0] ? err_buf : "Failed to initialize 3D shader context");
            destroy_shader_context(&sc);
            eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
            eglDestroyContext(dpy, ctx);
            eglTerminate(dpy);
            return 1;
        }
    }
    if (need_vram) {
        vc_ok = init_vram_context(&vc, vram_mb, intensity, err_buf, sizeof(err_buf));
        if (!vc_ok) {
            emit_error_json(err_buf[0] ? err_buf : "Failed to initialize VRAM compute context");
            destroy_vram_context(&vc);
            if (sc_ok) destroy_shader_context(&sc);
            eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
            eglDestroyContext(dpy, ctx);
            eglTerminate(dpy);
            return 1;
        }
    }

    double t_start = now_monotonic_s();
    g_bench_t0 = t_start;
    double t_last_emit = t_start;
    uint64_t passes = 0;
    uint64_t frames = 0;
    uint64_t artifact_pixels = 0;
    uint32_t max_delta = 0;
    uint64_t vram_errors = 0;
    uint64_t alu_errors = 0;
    uint64_t gl_errors = 0;
    double max_frame_ms = 0.0;

    while (!g_stop) {
        double elapsed = now_monotonic_s() - t_start;
        if (duration_s > 0 && elapsed >= (double)duration_s && passes >= 1) {
            break;
        }

        if (mode == MODE_SHADER) {
            run_shader_pass(&sc, passes, 0, &frames, &artifact_pixels, &max_delta, &gl_errors, &max_frame_ms);
        } else if (mode == MODE_TRANSIENT) {
            run_shader_pass(&sc, passes, 1, &frames, &artifact_pixels, &max_delta, &gl_errors, &max_frame_ms);
        } else if (mode == MODE_VRAM) {
            run_vram_pass(&vc, (uint32_t)passes, &vram_errors, &alu_errors, &gl_errors, &max_frame_ms);
        } else {
            run_shader_pass(&sc, passes, 0, &frames, &artifact_pixels, &max_delta, &gl_errors, &max_frame_ms);
            if (!g_stop) {
                run_vram_pass(&vc, (uint32_t)passes, &vram_errors, &alu_errors, &gl_errors, &max_frame_ms);
            }
        }
        passes += 1;

        double now_s = now_monotonic_s();
        if (now_s - t_last_emit >= 0.5) {
            emit_status_json(
                "progress",
                mode_str,
                now_s - t_start,
                passes,
                frames,
                artifact_pixels,
                max_delta,
                vram_errors,
                alu_errors,
                gl_errors,
                max_frame_ms,
                need_vram ? vram_mb : 0
            );
            t_last_emit = now_s;
        }
    }

    double total_elapsed = now_monotonic_s() - t_start;
    emit_status_json(
        "done",
        mode_str,
        total_elapsed,
        passes,
        frames,
        artifact_pixels,
        max_delta,
        vram_errors,
        alu_errors,
        gl_errors,
        max_frame_ms,
        need_vram ? vram_mb : 0
    );

    if (vc_ok) destroy_vram_context(&vc);
    if (sc_ok) destroy_shader_context(&sc);
    eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
    eglDestroyContext(dpy, ctx);
    eglTerminate(dpy);

    int has_err = (artifact_pixels > 0 || vram_errors > 0 || alu_errors > 0 || gl_errors > 0);
    return has_err ? 2 : 0;
}
