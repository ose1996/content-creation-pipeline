import { Composition } from "remotion";
import { Short, ShortProps, FPS } from "./Short";

const placeholder: ShortProps = {
  durationInSeconds: 5,
  voice: null,
  hook: { src: "", end: 3, title: "Title" },
  shots: [],
  words: [],
};

export const Root = () => (
  <Composition
    id="Short"
    component={Short}
    width={1080}
    height={1920}
    fps={FPS}
    durationInFrames={FPS * 5}
    defaultProps={placeholder}
    calculateMetadata={({ props }) => ({
      durationInFrames: Math.ceil(props.durationInSeconds * FPS),
    })}
  />
);
