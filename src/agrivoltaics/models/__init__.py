"""Models and decision logic.

* :mod:`~agrivoltaics.models.tracker_sim` - physics-based simulator of tracker strategies
  (light reaching the crop vs irradiance on the modules), calibrated on the export.
* :mod:`~agrivoltaics.models.tracker_tree` - decision-tree controller that picks the tracker
  strategy for each 12 h period.

Forecasting and anomaly detection are not started yet.
"""
