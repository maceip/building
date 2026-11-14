package dev.ide.core.backend

import dev.ide.core.BackendContext
import dev.ide.core.build.BuildRunner
import dev.ide.core.IdeServices
import dev.ide.ui.backend.AppLogUi
import dev.ide.ui.backend.BuildService
import dev.ide.ui.backend.BuildState
import dev.ide.ui.backend.RunConsoleUi
import dev.ide.ui.backend.RunTaskOption
import dev.ide.ui.backend.UiPermissionDecision
import dev.ide.ui.backend.UiPermissionRequest
import kotlinx.coroutines.flow.StateFlow

/** [BuildService] over the engine: build/run state, the run-task list, interactive console I/O, and the
 *  run-sandbox permission prompts. The observable flows re-point to the live engine on each project swap. */
internal class BuildBackend(private val ctx: BackendContext) : BuildService {
    /** The single point where the build/run engine is chosen — in-process or the `:build` daemon, decided by
     *  whether the host injected a remote-runner factory. See docs/build-process-isolation.md. */
    private fun runner(s: IdeServices): BuildRunner = ctx.buildRunnerFor(s)

    override val buildState: StateFlow<BuildState> = ctx.engineFlow(BuildState()) { runner(it).buildState }
    override fun runTasks(): List<RunTaskOption> = ctx.servicesOrNull?.let { runner(it).runTasks() } ?: emptyList()
    override fun runTask(id: String) {
        val services = ctx.servicesOrNull ?: return
        val release = services.retainSourceOperation()
        try { runner(services).runTask(id) } finally { release() }
    }
    override fun runBuild() {
        val services = ctx.servicesOrNull ?: return
        val release = services.retainSourceOperation()
        try { runner(services).runBuild() } finally { release() }
    }
    override fun stopBuild() {
        ctx.servicesOrNull?.let { runner(it).stopBuild() }
    }

    override val runConsole: StateFlow<RunConsoleUi?> = ctx.engineFlow<RunConsoleUi?>(null) { runner(it).runConsole }
    override fun sendRunInput(text: String) {
        ctx.servicesOrNull?.let { runner(it).sendRunInput(text) }
    }
    override fun closeRunInput() {
        ctx.servicesOrNull?.let { runner(it).closeRunInput() }
    }
    override fun sendRunPointer(action: Int, x: Float, y: Float) {
        ctx.servicesOrNull?.let { runner(it).sendRunPointer(action, x, y) }
    }
    override fun sendRunKey(action: Int, keyCode: Int, keyChar: Char) {
        ctx.servicesOrNull?.let { runner(it).sendRunKey(action, keyCode, keyChar) }
    }
    override fun sendRunScroll(x: Float, y: Float, notches: Int) {
        ctx.servicesOrNull?.let { runner(it).sendRunScroll(x, y, notches) }
    }
    override fun setRunSurfaceSize(widthPx: Int, heightPx: Int) {
        ctx.servicesOrNull?.let { runner(it).setRunSurfaceSize(widthPx, heightPx) }
    }

    override val permissionRequest: StateFlow<UiPermissionRequest?> =
        ctx.engineFlow<UiPermissionRequest?>(null) { runner(it).permissionRequest }
    override fun answerPermission(id: Int, decision: UiPermissionDecision) {
        ctx.servicesOrNull?.let { runner(it).answerPermission(id, decision) }
    }

    override val appLog: StateFlow<AppLogUi> = ctx.engineFlow(AppLogUi()) { runner(it).appLog }
    override fun clearAppLog() {
        ctx.servicesOrNull?.let { runner(it).clearAppLog() }
    }

    override fun listVariants(moduleName: String): List<String> = ctx.servicesOrNull?.listVariants(moduleName) ?: emptyList()
    override fun activeVariant(moduleName: String): String? = ctx.servicesOrNull?.activeVariant(moduleName)
    override fun setActiveVariant(moduleName: String, variant: String) {
        ctx.servicesOrNull?.setActiveVariant(moduleName, variant)
    }
}
