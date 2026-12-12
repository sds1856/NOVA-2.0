"""Qt-free hosting of the core and kernel for the desktop UI (M4).

``kernel_thread`` runs the kernel on its own thread and asyncio loop; ``ui_backend``
turns the real backend state into the UI's snapshots (``nova.ui.contracts``). Nothing
here imports Qt, and only ``nova.ui.contracts`` from the UI (architecture tests).
"""
