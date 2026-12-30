import asyncio

from moss.core import state


def test_ensure_tmux_processor_can_be_called_from_worker_thread():
    async def run():
        state.set_main_event_loop(asyncio.get_running_loop())
        state.tmux_queues.clear()
        state.tmux_active.clear()
        for task in list(state.tmux_processors.values()):
            task.cancel()
        state.tmux_processors.clear()

        sent = []

        def check_idle(_session_id):
            return True

        def send_input(session_id, message):
            sent.append((session_id, message))
            return {"success": True}

        state.tmux_queue_add("session-thread-test", "hello", "test")
        await asyncio.to_thread(
            state.ensure_tmux_processor,
            "session-thread-test",
            "test",
            check_idle,
            send_input,
        )
        for _ in range(20):
            if sent:
                break
            await asyncio.sleep(0.05)

        assert sent == [("session-thread-test", "hello")]

        for task in list(state.tmux_processors.values()):
            task.cancel()
        state.tmux_processors.clear()
        state.tmux_queues.clear()
        state.tmux_active.clear()

    asyncio.run(run())
