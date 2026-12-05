"""Exact expanded parameter selection; expiry and capital belong to the trial."""

from pydantic import Field

from app.domain.live.option_strategy import FrozenModel, Label, OptionIndex, OptionModel


class ExpandedParameters(FrozenModel):
    model: OptionModel
    index: OptionIndex
    configuration: Label
    shadow: bool = Field(default=False, strict=True)
