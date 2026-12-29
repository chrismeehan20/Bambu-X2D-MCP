# Third-party notices

## Project history

This independently maintained project derives from [VV1Git/bambu-mcp at d6ca91a](https://github.com/VV1Git/bambu-mcp/tree/d6ca91abab6cfb19bfd5441afa706846138cc954). The [MIT license](LICENSE) retains VV1Git's original copyright and permission notice. See [CHANGES.md](CHANGES.md) for changes made for the X2D.

## Interoperability and inspiration

Bambu Lab and Bambu Studio are the property of their respective owners. This project is independent and unaffiliated with Bambu Lab. It invokes a separately installed copy of [Bambu Studio](https://github.com/bambulab/BambuStudio) and resolves presets from that installation. Studio and its own [license](https://github.com/bambulab/BambuStudio/blob/master/LICENSE) are separate from this distribution.

The connector uses printer protocol identifiers including the numerical `stg_cur` values documented by [DeviceManager.cpp](https://github.com/bambulab/BambuStudio/blob/master/src/slic3r/GUI/DeviceManager.cpp). Status messages are written for this connector. Stage 0 retains the upstream “printing” label. The connector does not distribute Studio's source, UI text catalog, presets or networking plug-in.

[heyixuan2/bambu-studio-ai](https://github.com/heyixuan2/bambu-studio-ai) inspired the comparisons, model search, monitoring and nozzle regression tests. These features were implemented here independently.

## Test fixture

`tests/x2d_report.json` is adapted from [greghesp/ha-bambulab, tests/pybambu/X2D.json](https://github.com/greghesp/ha-bambulab/blob/main/tests/pybambu/X2D.json). It has been reduced and de-identified. Its license follows.

```text
MIT License

Copyright (c) 2023 ha-bambulab contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
