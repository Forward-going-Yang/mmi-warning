package com.wscf.push

import android.os.Handler
import android.os.Looper
import java.util.concurrent.CopyOnWriteArrayList

/**
 * 进程内连接状态（PushService 写、MainActivity 读）。
 *
 * 服务与界面在同一个进程，用回调列表就够，不需要广播或绑定服务：
 * 界面 onStart 注册、onStop 注销，注册时立刻回放当前状态。
 */
object PushState {

    private val mainHandler = Handler(Looper.getMainLooper())
    private val listeners = CopyOnWriteArrayList<(String) -> Unit>()

    /** 当前状态文案（后台线程也会读，用 @Volatile 保证可见性） */
    @Volatile
    var status: String = "未连接"
        private set

    /** 更新状态并通知所有监听者（回调切主线程） */
    fun update(newStatus: String) {
        status = newStatus
        mainHandler.post { listeners.forEach { it(newStatus) } }
    }

    /** 注册监听并立即回放当前状态 */
    fun addListener(listener: (String) -> Unit) {
        listeners.add(listener)
        mainHandler.post { listener(status) }
    }

    fun removeListener(listener: (String) -> Unit) {
        listeners.remove(listener)
    }
}
