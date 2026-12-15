package com.videodl.app

import androidx.compose.animation.core.animate
import androidx.compose.animation.core.spring
import androidx.compose.foundation.OverscrollEffect
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.input.nestedscroll.NestedScrollSource
import androidx.compose.ui.layout.Measurable
import androidx.compose.ui.layout.MeasureResult
import androidx.compose.ui.layout.MeasureScope
import androidx.compose.ui.node.LayoutModifierNode
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Velocity
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlin.math.abs

@Composable
fun rememberPageBounce(): OverscrollEffect {
    val limit = with(LocalDensity.current) { 96.dp.toPx() }
    return remember(limit) { PageBounce(limit) }
}

private class PageBounce(private val limit: Float) : OverscrollEffect {
    private var pull by mutableFloatStateOf(0f)
    private var rebound: Job? = null
    override val isInProgress get() = pull != 0f

    override val node: Modifier.Node = object : Modifier.Node(), LayoutModifierNode {
        override fun MeasureScope.measure(measurable: Measurable, constraints: Constraints): MeasureResult {
            val child = measurable.measure(constraints)
            return layout(child.width, child.height) {
                child.placeWithLayer(0, 0) {
                    val range = minOf(limit, size.height * 0.25f)
                    translationY = if (range > 0f) pull * range / (range + abs(pull)) else 0f
                }
            }
        }

        override fun onDetach() {
            rebound?.cancel()
            pull = 0f
        }
    }

    override fun applyToScroll(delta: Offset, source: NestedScrollSource, performScroll: (Offset) -> Offset): Offset {
        if (source != NestedScrollSource.UserInput || delta.y == 0f) return performScroll(delta)
        rebound?.cancel()
        // 反向拖动先收回越界位移，再滚动列表。
        val release = (-pull * 2f).coerceIn(minOf(0f, delta.y), maxOf(0f, delta.y))
        pull += release * 0.5f
        val remaining = delta - Offset(0f, release)
        val consumed = performScroll(remaining)
        val excess = remaining.y - consumed.y
        if (abs(excess) > 0.01f) pull = (pull + excess * 0.5f).coerceIn(-3 * limit, 3 * limit)
        return Offset(consumed.x, delta.y)
    }

    override suspend fun applyToFling(velocity: Velocity, performFling: suspend (Velocity) -> Velocity) {
        val consumed = performFling(if (pull == 0f) velocity else Velocity(velocity.x, 0f))
        val speed = (velocity.y - consumed.y).coerceIn(-limit * 36, limit * 36)
        if (!node.isAttached || (pull == 0f && abs(speed) < 1f)) return
        rebound?.cancel()
        rebound = node.coroutineScope.launch {
            animate(pull, 0f, initialVelocity = speed * 0.5f,
                animationSpec = spring(dampingRatio = 0.68f, stiffness = 310f)) { value, _ -> pull = value }
        }
    }
}
