"""Running must not require saving or discarding edits first.

A layer that is already in edit mode is the normal state while annotating, so
the tool writes into the open edit buffer and leaves committing to the user.
A layer that is not in edit mode is opened, written and committed as before.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from yield_pipeline.config import DEFAULT_CONFIG
from yield_pipeline.selected_workflow import write_selected


class _Field:
    def __init__(self, name, length=0): self._name, self._len = name, length
    def name(self): return self._name
    def length(self): return self._len


class _Fields(list):
    def indexFromName(self, name):
        return next((i for i, f in enumerate(self) if f.name() == name), -1)


class _Feature:
    def __init__(self, data): self._data = data
    def isValid(self): return True
    def __getitem__(self, key): return self._data.get(key)


class _Layer:
    """Just enough QgsVectorLayer to exercise the two edit-mode paths."""

    def __init__(self, editing=False):
        self._editing = editing
        self.committed = False
        self.rolled_back = False
        self._fields = _Fields([_Field('yield_to', 2000),
                                _Field('traffic_rule', 2000),
                                _Field('lane_type'), _Field('lane_morphology')])
        self.rows = {1: {'yield_to': None, 'traffic_rule': None,
                         'lane_type': 'centerline',
                         'lane_morphology': 'intersection'}}

    def id(self): return 'L'
    def isEditable(self): return self._editing
    def startEditing(self): self._editing = True; return True
    def commitChanges(self): self.committed = True; self._editing = False; return True
    def rollBack(self): self.rolled_back = True; self._editing = False; return True
    def fields(self): return self._fields
    def selectedFeatureIds(self): return [1]
    def getFeature(self, fid): return _Feature(self.rows[fid])

    def changeAttributeValue(self, fid, idx, value, old=None, skip_default=False):
        self.rows[fid][self._fields[idx].name()] = value
        return True


LANES = [{'attributes': {'fid': 'L:1'}}]
CELLS = {'L:1': '108_10012'}
RULES = {'L:1': 're_9'}


def test_layer_not_in_edit_mode_is_written_and_committed():
    layer = _Layer(editing=False)
    write_selected(layer, LANES, CELLS, RULES, DEFAULT_CONFIG, log=lambda *_: None)
    assert layer.rows[1]['yield_to'] == '108_10012'
    assert layer.rows[1]['traffic_rule'] == 're_9'
    assert layer.committed is True
    assert layer.isEditable() is False


def test_layer_already_in_edit_mode_is_written_but_not_committed():
    """The open edit session may hold the user's own unsaved work.

    Committing here would save that too, which is not this tool's to save.
    """
    layer = _Layer(editing=True)
    notes = []
    write_selected(layer, LANES, CELLS, RULES, DEFAULT_CONFIG, log=notes.append)
    assert layer.rows[1]['yield_to'] == '108_10012'
    assert layer.rows[1]['traffic_rule'] == 're_9'
    assert layer.committed is False
    assert layer.isEditable() is True
    assert any('not saved' in n.lower() for n in notes)


def test_failure_does_not_roll_back_someone_elses_edit_session():
    layer = _Layer(editing=True)
    layer.changeAttributeValue = lambda *a, **k: False   # force a write failure
    try:
        write_selected(layer, LANES, CELLS, RULES, DEFAULT_CONFIG, log=lambda *_: None)
    except RuntimeError:
        pass
    else:
        raise AssertionError('expected the write to fail')
    assert layer.rolled_back is False
    assert layer.isEditable() is True
