"""Layout normalizado para o renderizador vertical."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from src.editor.facecam import FacecamBox

Coordinate = Annotated[int, Field(ge=0, le=1000)]


class VisualLayout(BaseModel):
    layout_mode: Literal["split_webcam", "full_cam_irl"]
    webcam_box: tuple[Coordinate, Coordinate, Coordinate, Coordinate] | None = None
    subject_x: Coordinate | None = None

    @model_validator(mode="after")
    def geometry(self):
        if self.layout_mode == "split_webcam":
            if self.webcam_box is None:
                raise ValueError("O layout split exige a região da webcam.")
            top, left, bottom, right = self.webcam_box
            if bottom - top < 28 or right - left < 28:
                raise ValueError("A região da webcam é inválida.")
        elif self.webcam_box is not None:
            raise ValueError("O layout de cena inteira usa webcam_box=null.")
        return self

    def facecam(self) -> FacecamBox | None:
        if self.webcam_box is None:
            return None
        top, left, bottom, right = self.webcam_box
        return FacecamBox(x=left / 1000, y=top / 1000, width=(right - left) / 1000, height=(bottom - top) / 1000)
