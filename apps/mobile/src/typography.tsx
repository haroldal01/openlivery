import { createContext, useContext, type ComponentPropsWithRef } from "react";
import { StyleSheet, Text as NativeText, TextInput as NativeTextInput, type StyleProp, type TextStyle } from "react-native";

export const GeistReady = createContext(false);

function useGeistStyle(style: StyleProp<TextStyle>) {
  const ready = useContext(GeistReady);
  if (!ready) return style;

  const { fontFamily, fontWeight } = StyleSheet.flatten(style) ?? {};
  if (fontFamily) return style;

  const family = fontWeight === "700" || fontWeight === "bold" ? "GeistBold"
    : fontWeight === "600" ? "GeistSemibold" : "GeistRegular";
  return [style, { fontFamily: family, fontWeight: "normal" as const }];
}

export function Text({ style, ...props }: ComponentPropsWithRef<typeof NativeText>) {
  return <NativeText {...props} style={useGeistStyle(style)} />;
}

export function TextInput({ style, ...props }: ComponentPropsWithRef<typeof NativeTextInput>) {
  return <NativeTextInput {...props} style={useGeistStyle(style)} />;
}
