import {defineConfig} from 'vite';
import pluginPkg from '@motion-canvas/vite-plugin';

// CJS/ESM interop: depending on how vite loads this config, the plugin
// function may sit on .default
const motionCanvas: any = (pluginPkg as any).default ?? pluginPkg;

export default defineConfig({
  plugins: [motionCanvas()],
});
