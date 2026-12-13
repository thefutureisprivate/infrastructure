import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.Base64;
import javax.xml.parsers.SAXParserFactory;
import javax.xml.transform.sax.SAXSource;
import net.sf.saxon.lib.Feature;
import net.sf.saxon.s9api.Processor;
import net.sf.saxon.s9api.XdmItem;
import net.sf.saxon.trans.XPathException;
import org.xml.sax.InputSource;

public final class InvoiceXslt {
    private static SAXSource parse(InputSource input) throws Exception {
        var factory = SAXParserFactory.newDefaultInstance();
        factory.setNamespaceAware(true);
        factory.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true);
        return new SAXSource(factory.newSAXParser().getXMLReader(), input);
    }

    public static void main(String[] args) throws Exception {
        Path stylesheets = Path.of("/app/app/Services/EDocument/Standards/Validation").toRealPath();
        Path stylesheet = Path.of(args[0]).toRealPath();
        if (!stylesheet.startsWith(stylesheets) || !stylesheet.toString().endsWith(".xslt")) {
            throw new IllegalArgumentException("Expected a packaged invoice stylesheet");
        }

        var processor = new Processor(false);
        processor.setConfigurationProperty(Feature.ALLOW_EXTERNAL_FUNCTIONS, false);
        processor.setConfigurationProperty(Feature.ALLOWED_PROTOCOLS, "#none");
        processor.getUnderlyingConfiguration().setResourceResolver(request -> {
            try {
                Path resource = Path.of(URI.create(request.uri)).toRealPath();
                if (!resource.startsWith(stylesheets) ||
                    !(resource.toString().endsWith(".xml") || resource.toString().endsWith(".xslt"))) {
                    throw new IllegalArgumentException("Expected a packaged invoice resource");
                }
                return parse(new InputSource(resource.toUri().toString()));
            } catch (Exception failure) {
                throw new XPathException("External invoice resource denied", failure);
            }
        });

        var compiler = processor.newXsltCompiler();
        var transformer = compiler.compile(parse(new InputSource(stylesheet.toUri().toString()))).load30();
        var xml = processor.newDocumentBuilder().build(parse(new InputSource(System.in)));
        transformer.setGlobalContextItem(xml);
        if (args[1].equals("html")) {
            transformer.applyTemplates(xml, transformer.newSerializer(System.out));
            return;
        }
        for (XdmItem item : transformer.applyTemplates(xml)) {
            byte[] value = item.getStringValue().getBytes(StandardCharsets.UTF_8);
            System.out.println(Base64.getEncoder().encodeToString(value));
        }
    }
}
