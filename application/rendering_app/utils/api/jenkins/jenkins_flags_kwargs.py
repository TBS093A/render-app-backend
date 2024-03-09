from utils.env_singleton import EnvSingleton


class AbstractFlags:

    software = None

    flags = ""

    def get_flags(self):
        return self.flags


class BlenderLogsFlags(AbstractFlags):

    software = "blender"

    def __init__(
        self,
        log_match: str = None,
        log_level: int = None,
        log_show_basename: bool = False,
        log_show_backtrace: bool = False,
        log_show_timestamp: bool = False,
        log_file: str = None,
    ):
        """
        Logging Options:
            --log <match>
                    Enable logging categories, taking a single comma separated argument.
                    Multiple categories can be matched using a '.*' suffix,
                    so '--log "wm.*"' logs every kind of window-manager message.
                    Sub-string can be matched using a '*' prefix and suffix,
                    so '--log "*undo*"' logs every kind of undo-related message.
                    Use "^" prefix to ignore, so '--log "*,^wm.operator.*"' logs all except for 'wm.operators.*'
                    Use "*" to log everything.

            --log-level <level>
                    Set the logging verbosity level (higher for more details) defaults to 1,
                    use -1 to log all levels.

            --log-show-basename
                    Only show file name in output (not the leading path).

            --log-show-backtrace
                    Show a back trace for each log message (debug builds only).

            --log-show-timestamp
                    Show a timestamp for each log message in seconds since start.

            --log-file <filepath>
                    Set a file to output the log to.
        """
        if log_match != None:
            self.flags += f"--log { log_match } "
        if log_level != None:
            self.flags += f"--log-level { log_level } "
        if log_show_basename:
            self.flags += "--log-show-basename "
        if log_show_backtrace:
            self.flags += "--log-show-backtrace "
        if log_show_timestamp:
            self.flags += "--log-show-timestamp "
        if log_file != None:
            self.flags += f"--log-file { log_file } "


class BlenderPythonFlags(AbstractFlags):

    software = "blender"

    def __init__(
        self,
        enable_autoexec: bool = False,
        disable_autoexec: bool = False,
        python_filepath: str = None,
        python_text: str = None,
        python_expr: str = None,
        python_console: bool = False,
        python_exit_code: int = None,
        python_use_system_env: bool = False,
        addons: str = None,
    ):
        """
        Python Options:
            -y or --enable-autoexec
                    Enable automatic Python script execution.

            -Y or --disable-autoexec
                    Disable automatic Python script execution (pydrivers & startup scripts), (compiled as non-standard default).

            -P or --python <filepath>
                    Run the given Python script file.

            --python-text <name>
                    Run the given Python script text block.

            --python-expr <expression>
                    Run the given expression as a Python script.

            --python-console
                    Run Blender with an interactive console.

            --python-exit-code <code>
                    Set the exit-code in [0..255] to exit if a Python exception is raised
                    (only for scripts executed from the command line), zero disables.

            --python-use-system-env
                    Allow Python to use system environment variables such as 'PYTHONPATH' and the user site-packages directory.

            --addons <addon(s)>
                    Comma separated list (no spaces) of add-ons to enable in addition to any default add-ons.
        """
        if enable_autoexec:
            self.flags += "--enable-autoexec "
        if disable_autoexec:
            self.flags += "--disable-autoexec "
        if python_filepath != None:
            self.flags += f"--python { python_filepath } "
        if python_text != None:
            self.flags += f"--python-text { python_text } "
        if python_expr != None:
            self.flags += f"--python-expr { python_expr } "
        if python_console:
            self.flags += "--python-console "
        if python_exit_code != None:
            self.flags += f"--python-exit-code { python_exit_code } "
        if python_use_system_env:
            self.flags += "--python-use-system-env "
        if addons != None:
            self.flags += f"--addons { addons } "


class BlenderAnimationPlaybackFlags(AbstractFlags):

    software = "blender"

    def __init__(
        self,
        open_with_lower_left_corner_at: str = None,
        read_from_disk: bool = None,
        specify_fps: int = None,
        specify_fps_base: int = None,
        set_frame_step: int = None,
        play_from: int = None,
        play_until: int = None,
        cache_memory: int = None,
    ):
        """
        Animation Playback Options:
            -a <options> <file(s)>
            Instead of showing Blender's user interface, this runs Blender as an animation player,
            to view movies and image sequences rendered in Blender (ignored if '-b' is set).

            Playback Arguments:

            -p <sx> <sy>
                    Open with lower left corner at <sx>, <sy>.
            -m
                    Read from disk (Do not buffer).
            -f <fps> <fps-base>
                    Specify FPS to start with.
            -j <frame>
                    Set frame step to <frame>.
            -s <frame>
                    Play from <frame>.
            -e <frame>
                    Play until <frame>.
            -c <cache_memory>
                    Amount of memory in megabytes to allow for caching images during playback.
                    Zero disables (clamping to a fixed number of frames instead).
        """
        if open_with_lower_left_corner_at != None:
            self.flags += f"-p { open_with_lower_left_corner_at } "
        if read_from_disk != None:
            self.flags += "-m "
        if specify_fps != None and specify_fps_base != None:
            self.flags += f"-f { specify_fps} { specify_fps_base } "
        if set_frame_step != None:
            self.flags += f"-j { set_frame_step } "
        if play_from != None:
            self.flags += f"-s { play_from } "
        if play_until != None:
            self.flags += f"-e { play_until } "
        if cache_memory != None:
            self.flags += f"-c { cache_memory } "


class BlenderFormatFlags(AbstractFlags):

    software = "blender"

    def __init__(
        self,
        render_format: str = "PNG",
        use_extension: bool = True,
    ):
        """
        Format Options:
        -F or --render-format <format>
                Set the render format.
                Valid options are:
                'TGA' 'RAWTGA' 'JPEG' 'IRIS' 'IRIZ' 'AVIRAW' 'AVIJPEG' 'PNG' 'BMP'

                Formats that can be compiled into Blender, not available on all systems:
                'HDR' 'TIFF' 'OPEN_EXR' 'OPEN_EXR_MULTILAYER' 'MPEG' 'CINEON' 'DPX' 'DDS' 'JP2' 'WEBP'

        -x or --use-extension <bool>
                Set option to add the file extension to the end of the file.
        """
        if render_format != None:
            self.flags += f"--render-format { render_format } "
        if use_extension:
            self.flags += "--use-extension { use_extension } "


class BlenderRenderFlags(AbstractFlags):

    software = "blender"

    def __init__(
        self,
        render_in_background: bool = True,
        render_animation: bool = False,
        render_scene: str = None,
        render_frame: int = None,
        render_start_frame: int = None,
        render_end_frame: int = None,
        render_jump_frame: int = None,
        render_output_path: str = "//render",
        render_engine: str = "CYCLES",
        render_threads: int = None,
    ):
        """
        Render Options:
        -b or --background
                Run in background (often used for UI-less rendering).

        -a or --render-anim
                Render frames from start to end (inclusive).

        -S or --scene <name>
                Set the active scene <name> for rendering.

        -f or --render-frame <frame>
                Render frame <frame> and save it.

                * +<frame> start frame relative, -<frame> end frame relative.
                * A comma separated list of frames can also be used (no spaces).
                * A range of frames can be expressed using '..' separator between the first and last frames (inclusive).


        -s or --frame-start <frame>
                Set start to frame <frame>, supports +/- for relative frames too.

        -e or --frame-end <frame>
                Set end to frame <frame>, supports +/- for relative frames too.

        -j or --frame-jump <frames>
                Set number of frames to step forward after each rendered frame.

        -o or --render-output <path>
                Set the render path and file name.
                Use '//' at the start of the path to render relative to the blend-file.

                The '#' characters are replaced by the frame number, and used to define zero padding.

                * 'animation_##_test.png' becomes 'animation_01_test.png'
                * 'test-######.png' becomes 'test-000001.png'

                When the filename does not contain '#', The suffix '####' is added to the filename.

                The frame number will be added at the end of the filename, eg:
                # blender -b animation.blend -o //render_ -F PNG -x 1 -a
                '//render_' becomes '//render_####', writing frames as '//render_0001.png'

        -E or --engine <engine>
                Specify the render engine.
                Use '-E help' to list available engines:
                Blender Engine Listing:
                    BLENDER_EEVEE
                    BLENDER_WORKBENCH
                    CYCLES

        -t or --threads <threads>
                Use amount of <threads> for rendering and other operations
                [1-1024], 0 for systems processor count.
        """
        if render_in_background:
            self.flags += "--background "
        if render_scene != None:
            self.flags += f"--scene { render_scene } "
        if render_start_frame != None:
            self.flags += f"--frame-start { render_start_frame } "
        if render_end_frame != None:
            self.flags += f"--frame-end { render_end_frame } "
        if render_jump_frame != None:
            self.flags += f"--frame-jump { render_jump_frame } "
        if render_output_path != None:
            self.flags += f"--render-output { render_output_path } "
        if render_engine != None:
            self.flags += f"--engine { render_engine } "
        if render_threads != None:
            self.flags += f"--threads { render_threads } "
        # last arguments below must be invoked as last arguments
        # instead blender will throw an error
        if render_animation and render_frame == None:
            self.flags += "--render-anim "
            # UNSECURE: `--render-anim` allows to render infinity frames
        if render_frame != None and render_animation == False:
            self.flags += f"--render-frame { render_frame } "
