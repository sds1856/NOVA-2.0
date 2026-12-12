"""Qt-free view models: they turn ``StatusSnapshot`` values into what the widgets show.

Nothing here invents a state: every value comes from a snapshot the runtime built from
real backend state. Kept free of Qt so it can be tested without a display.
"""
